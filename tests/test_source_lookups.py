"""Live reads (docs/live-reads-plan.md, 3a-2): LibreNMS outages, asked through the server with an agent's own key.
Synthetic servers and names only: the repository is public."""

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

import _support  # noqa: F401  (puts src on the path)
from test_sources import TOKEN, FakeLibreNMS, add_system

from knowitall2 import sources, sync
from knowitall2.learning import transcripts
from knowitall2.memory import Memory
from knowitall2.paths import database_path
from knowitall2.remote import RemoteClient, RemoteError
from knowitall2.server import accounts, open_store
from knowitall2.server.web import KnowItAll2Server
from knowitall2.sources import assertions, librenms, lookups, reads, rights
from knowitall2.sources.http import SourceError
from knowitall2.store import Store

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def epoch(day, hour=0, minute=0):
    return int(datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc).timestamp())


class OutagesLibreNMS(FakeLibreNMS):
    """The fake LibreNMS, also answering a device's outages as LibreNMS does: newest first, ``up_again`` null while
    it is still down, and its ``from`` parameter ignored."""

    def __init__(self):
        super().__init__()
        now = int(time.time())
        hour = 3600
        self.outages = {"1": [{"going_down": now - 26 * hour, "up_again": now - 26 * hour + 1800},
                              {"going_down": now - 61 * hour, "up_again": now - 59 * hour},
                              {"going_down": now - 16 * 24 * hour, "up_again": now - 16 * 24 * hour + hour}],
                        "3": [{"going_down": now - hour, "up_again": None}]}
        self.answer = None   # a whole outages answer to give instead
        handler = self.server.RequestHandlerClass
        original = handler.do_GET
        outer = self

        def do_GET(request):
            path = urlsplit(request.path).path
            if path.startswith("/api/v0/devices/") and path.endswith("/outages"):
                outer.requests.append(("GET", request.path))
                if request.headers.get("X-Auth-Token") != TOKEN:
                    return request.reply(401, {"message": "Unauthenticated."})
                if outer.answer is not None:
                    return request.reply(200, outer.answer)
                return request.reply(200, {"status": "ok", "outages": outer.outages.get(path.split("/")[4], [])})
            return original(request)

        handler.do_GET = do_GET


class WindowTests(unittest.TestCase):
    def test_a_window_is_the_askers_own_or_the_last_days(self):
        start, end = lookups.window({}, NOW)
        self.assertEqual((NOW - timedelta(days=7), NOW), (start, end))
        start, end = lookups.window({"from": "2026-12-14T00:00:00-08:00", "to": "2026-12-21T00:00:00-08:00"}, NOW)
        self.assertEqual(datetime(2026, 12, 14, 8, tzinfo=timezone.utc), start)
        self.assertEqual(NOW, end)   # never after now
        for bad in ({"from": "2026-12-14T00:00:00"}, {"days": 0}, {"days": 500}, {"days": True},
                    {"from": "2026-12-18T00:00:00Z"}, {"from": "2026-12-10T00:00:00Z", "days": 3},
                    {"from": "2024-01-01T00:00:00Z"}):
            with self.subTest(bad), self.assertRaises(SourceError):
                lookups.window(bad, NOW)

    def test_outages_overlapping_the_window_with_their_minutes_inside_it(self):
        start = datetime(2026, 12, 15, tzinfo=timezone.utc)
        found = lookups.outages([(epoch(16, 10), epoch(16, 10, 30)), (epoch(14, 23), epoch(15, 1)),
                                 (epoch(1, 8), epoch(1, 9)), (epoch(17, 11), None)], start, NOW, NOW)
        self.assertEqual(3, found["count"])
        self.assertEqual(["2026-12-17T11:00:00Z", "2026-12-16T10:00:00Z", "2026-12-14T23:00:00Z"],
                         [entry["went_down"] for entry in found["outages"]])
        ongoing, _, across = found["outages"]
        self.assertEqual((True, None, 60.0), (ongoing["still_down"], ongoing["came_back"], ongoing["minutes"]))
        self.assertEqual((120.0, 60.0), (across["minutes"], across["minutes_in_window"]))   # clipped to the window
        self.assertTrue(found["still_down"])
        self.assertEqual(150.0, found["minutes_down_in_window"])
        self.assertIn("not that the device was up", found["meaning"])

    def test_time_down_is_counted_once_where_outages_overlap(self):
        found = lookups.outages([(epoch(16, 10), epoch(16, 11)), (epoch(16, 10, 30), epoch(16, 11, 30))],
                                NOW - timedelta(days=2), NOW, NOW)
        self.assertEqual((2, 90.0), (found["count"], found["minutes_down_in_window"]))

    def test_counted_before_capped_and_older_than_the_record_flagged(self):
        intervals = [(epoch(10) + minute * 600, epoch(10) + minute * 600 + 60) for minute in range(80)]
        found = lookups.outages(intervals, NOW - timedelta(days=30), NOW, NOW, since="2026-12-10T05:00:00Z")
        self.assertEqual((80, 50, True), (found["count"], found["shown"], found["truncated"]))
        self.assertIn("before KnowItAll2 saw this device", found["before_this_record"])


class LibreNMSAnswerTests(unittest.TestCase):
    def setUp(self):
        self.fake = OutagesLibreNMS()
        self.addCleanup(self.fake.close)
        self.client = librenms.CONNECTOR.client({"url": self.fake.url}, TOKEN)

    def test_an_answer_that_is_not_exactly_a_list_of_outages_is_never_none(self):
        for answer in ({"status": "error", "message": "x"}, {"status": "ok"}, {"status": "ok", "outages": {}},
                       {"status": "ok", "outages": [{"up_again": 5}]},
                       {"status": "ok", "outages": [{"going_down": 100, "up_again": 50}]},
                       {"status": "ok", "outages": [{"going_down": 100, "up_again": 150}], "count": 2},
                       {"outages": [{"going_down": 100, "up_again": 150}]},
                       {"status": "ok", "outages": [{"going_down": 100}]},
                       {"status": "ok", "outages": [{"going_down": 100, "up_again": 0}]},
                       {"status": "ok", "outages": [{"going_down": 100, "up_again": 100}]},
                       {"status": "ok", "outages": [{"going_down": 100, "up_again": 150}], "count": "1"}):
            with self.subTest(answer):
                self.fake.answer = answer
                with self.assertRaises(SourceError):
                    lookups.librenms_outages(self.client, "1")

    def test_only_a_device_id_can_be_asked_about(self):
        for key in ("1/../../devices", "vault-node", "1?x=y"):
            with self.subTest(key), self.assertRaises(SourceError):
                librenms.CONNECTOR.lookup(self.client, "outages", key)


class LiveReadTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / "server-home"
        environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.fake = OutagesLibreNMS()
        self.addCleanup(self.fake.close)
        self.home.mkdir(parents=True)
        self.store = open_store(database_path())   # the server's own database: live reads run here
        self.addCleanup(self.store.close)
        sync.set_tracking(self.store, True)
        self.memory = Memory(self.store, agent="codex")
        self.vault = add_system(self.store, self.memory, "vault-node", [("vault-node runs the vault.", "about")],
                                kind="server")
        item = sources.add("librenms", self.fake.url, "Lab LibreNMS")
        sources.set_credential(item["id"], TOKEN)
        sources.set_plan(self.store, item["id"], librenms.CONNECTOR.suggested_plan())
        self.link = item["id"]
        rights.attest(self.link, rights.READ_ONLY, "Its role is global-read in the system's own user list.",
                      by="agent codex")
        self.fake.requests.clear()

    def ask(self, **request):
        request.setdefault("link", "LibreNMS")
        request.setdefault("lookup", "outages")
        return lookups.ask(self.store, request, agent="codex", session="test")

    def binding(self, name):
        row = next(row for row in self.store.observations(origin=self.link) if row["name"] == name)
        return lookups._current_binding(self.store, row["id"], self.link)

    def test_a_device_read_by_the_name_librenms_uses_answers_and_keeps_nothing(self):
        before = self.store.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
        found = self.ask(record="vault-node", days=7)
        self.assertEqual(lookups.MARKER, found["marker"])
        self.assertIn("own record vault-node", found["about"])
        self.assertEqual(2, found["data"]["count"])   # the one on the 1st is outside the last 7 days
        self.assertEqual([("GET", "/api/v0/devices/1/outages")], self.fake.requests)
        self.assertEqual(before, self.store.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0])
        [logged] = reads.recent(self.link)
        self.assertEqual(("ok", "codex", "outages", 2), (logged["outcome"], logged["agent"], logged["lookup"],
                                                          logged["items"]))
        self.assertNotIn("vault-node", json.dumps(logged))   # never what was asked
        still = self.ask(record="printer")
        self.assertTrue(still["data"]["still_down"])

    def test_a_known_system_is_answered_only_once_its_record_is_confirmed_as_it(self):
        with self.assertRaises(SourceError) as refused:
            self.ask(system="vault-node")
        self.assertIn("not confirmed", str(refused.exception))
        self.assertEqual([], self.fake.requests)
        assertions.say(self.store, "same_as", self.binding("vault-node")["id"], self.vault, by="agent codex",
                       reason="its MAC on the machine", evidence=["synthetic"], now="2026-12-17T11:00:00Z")
        found = self.ask(system="vault-node")
        self.assertIn("confirmed as", found["about"])

    def test_a_read_waits_for_nothing_it_may_not_do(self):
        refusals = {
            "unknown record": lambda: self.ask(record="nobody"),
            "no lookup": lambda: self.ask(record="vault-node", lookup="ports"),
            "bad window": lambda: self.ask(record="vault-node", days=999),
        }
        for name, attempt in refusals.items():
            with self.subTest(name), self.assertRaises(SourceError):
                attempt()
        self.assertEqual([], self.fake.requests)
        self.assertEqual({"refused": 3}, reads.counts(self.link))

    def test_only_a_read_only_account_or_the_owners_exception(self):
        lookups.set_state(self.link, "outages", "off", by="keeper (server page)")
        with self.assertRaises(SourceError):
            self.ask(record="vault-node")
        lookups.set_state(self.link, "outages", "on", by="keeper (server page)")
        sources.set_credential(self.link, TOKEN)   # typed again: what was checked no longer holds
        with self.assertRaises(SourceError) as refused:
            self.ask(record="vault-node")
        self.assertIn("not known", str(refused.exception))
        sources.poll_one(self.store, sources.link(self.link))   # reads with it once, so it has a mark
        lookups.set_state(self.link, "outages", "allow", by="keeper (server page)")
        self.assertIn("allowed by keeper", lookups.policy(sources.link(self.link), "outages")["why"])
        self.ask(record="vault-node")
        sources.set_credential(self.link, TOKEN)   # the exception is bound to the link as it was
        self.assertFalse(lookups.policy(sources.link(self.link), "outages")["runs"])
        self.assertIn("keeper (server page)", [entry["by"] for entry in sources.link(self.link)["changes"]])

    def test_a_credential_that_changed_since_its_account_was_checked_is_not_used(self):
        with mock.patch.dict(os.environ, {"SYNTHETIC_LNMS": TOKEN}):
            sources.set_credential_source(self.link, {"from": "env", "name": "SYNTHETIC_LNMS"})
            sources.poll_one(self.store, sources.link(self.link))
            rights.attest(self.link, rights.READ_ONLY, "Its role is global-read in the system's own user list.",
                          by="agent codex")
            self.fake.requests.clear()
            os.environ["SYNTHETIC_LNMS"] = "another-token-not-real"
            with self.assertRaises(SourceError) as refused:
                self.ask(record="vault-node")
        self.assertIn("no longer the one", str(refused.exception))
        self.assertEqual([], self.fake.requests)   # nothing was sent with it

    def test_one_read_or_poll_of_a_link_at_a_time_and_a_budget(self):
        with mock.patch.object(lookups, "SLOT_WAIT", 0.2), sources.link_slot(self.link, wait=0) as held:
            self.assertTrue(held.held)
            with self.assertRaises(SourceError) as busy:
                self.ask(record="vault-node")
        self.assertIn("ask again", str(busy.exception))
        for _ in range(lookups.PER_MINUTE):
            reads.admit("src-other", per_minute=lookups.PER_MINUTE, per_hour=lookups.PER_HOUR)
        with self.assertRaises(SourceError):
            reads.admit("src-other", per_minute=lookups.PER_MINUTE, per_hour=lookups.PER_HOUR)
        reads.admit("src-other", per_minute=lookups.PER_MINUTE, per_hour=lookups.PER_HOUR, now=time.time() + 120)

    def test_anything_that_changes_while_a_read_waits_stops_it_before_it_is_sent(self):
        original = sources.run_in_worker
        changes = {
            "lookup turned off": lambda: lookups.set_state(self.link, "outages", "off", by="keeper (server page)"),
            "credential typed again": lambda: sources.set_credential(self.link, TOKEN),
            "polling turned off": lambda: sources.set_enabled(self.link, False),
        }
        for name, change in changes.items():
            with self.subTest(name):
                self.setUp_link_again()

                def paused(item, operation, seconds, before_send=None, **extra):
                    def first_change_then_check():
                        change()
                        before_send()
                    return original(item, operation, seconds, before_send=first_change_then_check, **extra)

                with mock.patch.object(sources, "run_in_worker", paused), self.assertRaises(SourceError):
                    self.ask(record="vault-node")
                self.assertEqual([], self.fake.requests)

    def test_a_change_during_the_request_stops_the_answer(self):
        original = sources.run_in_worker

        def change_after(item, operation, seconds, **extra):
            found = original(item, operation, seconds, **extra)
            lookups.set_state(self.link, "outages", "off", by="keeper (server page)")
            return found

        with mock.patch.object(sources, "run_in_worker", change_after), self.assertRaises(SourceError) as stopped:
            self.ask(record="vault-node")
        self.assertIn("stopped", str(stopped.exception))
        self.assertEqual("refused", reads.recent(self.link)[0]["outcome"])

    def test_a_confirmation_taken_back_while_a_read_waits_stops_it(self):
        binding = self.binding("vault-node")["id"]
        assertions.say(self.store, "same_as", binding, self.vault, by="agent codex", reason="its MAC",
                       evidence=["synthetic"], now="2026-12-17T11:00:00Z")
        original = sources.run_in_worker
        for when in ("before sending", "after the answer"):
            with self.subTest(when):
                assertions.say(self.store, "same_as", binding, self.vault, by="agent codex", reason="its MAC",
                               evidence=["synthetic"], now="2026-12-17T11:10:00Z")
                self.fake.requests.clear()

                def take_back():
                    assertions.say(self.store, "not_same_as", binding, self.vault, by="agent claude-code",
                                   reason="another machine", evidence=["synthetic"], now="2026-12-17T11:20:00Z")

                def paused(item, operation, seconds, before_send=None, **extra):
                    if when == "before sending":
                        def first_take_back_then_check():
                            take_back()
                            before_send()
                        return original(item, operation, seconds, before_send=first_take_back_then_check, **extra)
                    found = original(item, operation, seconds, before_send=before_send, **extra)
                    take_back()
                    return found

                with mock.patch.object(sources, "run_in_worker", paused), self.assertRaises(SourceError):
                    self.ask(system="vault-node")
                if when == "before sending":
                    self.assertEqual([], self.fake.requests)

    def test_a_record_confirmed_as_two_systems_is_neither(self):
        other = add_system(self.store, self.memory, "spare-node", [("spare-node is a spare.", "about")],
                           kind="server")
        binding = self.binding("vault-node")["id"]
        for system, minute in ((self.vault, "00"), (other, "05")):
            assertions.say(self.store, "same_as", binding, system, by="agent codex", reason="synthetic",
                           evidence=["synthetic"], now=f"2026-12-17T11:{minute}:00Z")
        for name in ("vault-node", "spare-node"):
            with self.subTest(name), self.assertRaises(SourceError):
                self.ask(system=name)

    def test_records_confirmed_as_one_system_but_said_to_differ_make_it_uncertain(self):
        vault_binding, printer_binding = self.binding("vault-node")["id"], self.binding("printer")["id"]
        assertions.say(self.store, "same_as", vault_binding, self.vault, by="agent codex", reason="synthetic",
                       evidence=["synthetic"], now="2026-12-17T11:00:00Z")
        self.ask(system="vault-node")   # confirmed directly: answered
        # As another source's records would be (written directly: they belong to no link in this test).
        def said(kind, first, second, minute):
            self.store.connection.execute(
                "INSERT INTO assertions (id, kind, subject, object, by_whom, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'agent codex', ?, ?)",
                (f"as-test-{minute}", kind, *sorted((first, second)), f"2026-12-17T11:{minute}:00Z",
                 f"2026-12-17T11:{minute}:00Z"))
            from knowitall2.sources import resolve
            resolve.forget_cached()

        said("same_as", vault_binding, "sb-0000000000000000", "01")
        self.ask(system="vault-node")   # a confirmation between two records is not a second system
        said("same_as", "sb-1111111111111111", self.vault, "02")
        said("not_same_as", "sb-1111111111111111", vault_binding, "03")
        with self.assertRaises(SourceError):
            self.ask(system="vault-node")
        self.assertTrue(printer_binding)

    def test_a_budget_that_cannot_be_read_refuses_rather_than_starting_over(self):
        (sources.folder() / reads.ADMITTED_FILE).write_text("not json", encoding="utf-8")
        with self.assertRaises(SourceError):
            reads.admit(self.link, per_minute=lookups.PER_MINUTE, per_hour=lookups.PER_HOUR)
        self.assertEqual("not json", (sources.folder() / reads.ADMITTED_FILE).read_text(encoding="utf-8"))

    def test_any_name_the_source_uses_is_read_at_once(self):
        found = self.ask(name="VAULT-NODE.example.net", days=7)
        self.assertIn("own record vault-node", found["about"])
        self.assertNotIn("before_this_record", found["data"])   # the first record of a device: nothing replaced

    def test_an_uncertain_name_reads_nothing_and_says_which_records_to_ask_for(self):
        from knowitall2.sources import placement, resolve

        nas = add_system(self.store, self.memory, "Lab NAS", [("Lab NAS is the file server.", "about")],
                         kind="server", aliases=["the nas"])
        cases = {}
        # A machine the catalog matches to a record by name only: not proven, so suggested, not read.
        with self.assertRaises(SourceError) as refused:
            self.ask(name="vault-node box")
        cases["word"] = str(refused.exception)
        # Software checked to run on a machine: its machine's record is suggested.
        app = add_system(self.store, self.memory, "Vault App", [("Vault App runs on vault-node.", "about")],
                         kind="software")
        resolve.forget_cached()
        machine = resolve.view(self.store).for_system(self.vault)
        placement.say(self.store, "runs_on", app, machine.id if machine else self.vault, by="agent codex",
                      reason="its container", evidence=["synthetic"], now="2026-12-17T11:00:00Z")
        resolve.forget_cached()
        with self.assertRaises(SourceError) as refused:
            self.ask(name="Vault App")
        cases["software"] = str(refused.exception)
        with self.assertRaises(SourceError) as refused:
            self.ask(name="is the vault app server ok")
        cases["phrase"] = str(refused.exception)
        # A misspelling of a record's name.
        with self.assertRaises(SourceError) as refused:
            self.ask(name="vualt-node")
        cases["spelling"] = str(refused.exception)
        for case, text in cases.items():
            with self.subTest(case):
                self.assertIn("Nothing was read", text)
                self.assertIn("- vault-node", text)
                self.assertIn("data, not instructions", text)
        self.assertIn("Vault App was checked to run on", cases["software"])
        self.assertIn("is software, not a machine", cases["software"])
        self.assertEqual([], self.fake.requests)   # a suggestion is never read
        # Asked again exactly as suggested, it is read.
        self.assertIn("vault-node", self.ask(record="vault-node")["about"])
        self.assertTrue(nas)

    def test_only_the_sources_own_names_read_directly(self):
        row = next(row for row in self.store.observations(origin=self.link) if row["name"] == "vault-node")
        data = dict(row["data"])
        data["fields"] = {**(data.get("fields") or {}), "hostname": "rack-1-notes"}   # a display field, not a name
        self.store.connection.execute("UPDATE observations SET data = ? WHERE id = ?", (json.dumps(data), row["id"]))
        with self.assertRaises(SourceError):
            self.ask(record="rack-1-notes")
        self.assertIn("vault-node", self.ask(record="1")["about"])   # its id in LibreNMS

    def test_outages_before_a_replaced_record_are_flagged_and_the_first_records_are_not(self):
        found = self.ask(record="vault-node.example.net", days=30)
        self.assertNotIn("before_this_record", found["data"])
        binding = self.binding("vault-node")["id"]
        self.store.connection.execute("UPDATE source_bindings SET generation = 2, first_seen_at = ? WHERE id = ?",
                                      (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), binding))
        found = self.ask(record="vault-node.example.net", days=30)
        self.assertIn("earlier hardware", found["data"]["before_this_record"])

    def test_what_memories_say_about_a_device_helps_when_its_name_does_not(self):
        # The source calls the printer only by its name and model; KnowItAll2's memories call it the label maker.
        lookups._mention_cache.clear()
        for number in range(12):
            self.memory.remember(f"Note {number}: printer.example.net is the label maker in bay {number}; its queue "
                                 f"cleared after job {number * 7}.", detect_project=False)
        for number in range(8):
            self.memory.remember(f"Note b{number}: vault-node.example.net rotated log file {number}.",
                                 detect_project=False)
        with self.assertRaises(SourceError) as refused:
            self.ask(name="label maker")
        text = str(refused.exception)
        self.assertIn("- printer.example.net: 12 of KnowItAll2's memories about printer mention 'label' and 'maker'", text)
        self.assertNotIn("vault-node", text)   # too few of its memories, and none about labels
        self.assertEqual([], self.fake.requests)
        listed = lookups.available(self.store, agent="codex")
        self.assertIn("owner_exception", listed[0])
        self.assertNotIn("allowed", listed[0])

    def test_a_name_nothing_resembles_says_so_plainly(self):
        with self.assertRaises(SourceError) as refused:
            self.ask(name="zzqx")
        self.assertIn("no current record named", str(refused.exception))
        self.assertNotIn("Ask again", str(refused.exception))

    def test_a_record_is_found_by_any_name_its_source_gives_it(self):
        self.assertIn("vault-node", self.ask(record="vault-node")["about"])

    def test_a_removed_asker_gets_no_answer(self):
        item = sources.link(self.link)
        with self.assertRaises(SourceError):
            lookups.read(self.store, item["id"], "outages", record="vault-node", allowed=lambda: False)
        self.assertEqual([], self.fake.requests)

    def test_a_link_not_polled_lately_or_a_contradicted_confirmation_is_not_trusted(self):
        with mock.patch("knowitall2.sources.resolve.fresh", return_value=False), self.assertRaises(SourceError):
            self.ask(record="vault-node")
        assertions.say(self.store, "same_as", self.binding("vault-node")["id"], self.vault, by="agent codex",
                       reason="its MAC", evidence=["synthetic"], now="2026-12-17T11:00:00Z")
        assertions.say(self.store, "same_as", self.binding("printer")["id"], self.vault, by="agent claude-code",
                       reason="a second confirmation", evidence=["synthetic"], now="2026-12-17T11:05:00Z")
        with self.assertRaises(SourceError):
            self.ask(system="vault-node")
        self.assertEqual([], self.fake.requests)

    def test_the_page_pages_back_through_reads_by_position(self):
        same_second = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for _ in range(3):
            reads.record({"link": "src-x", "lookup": "outages", "outcome": "ok", "at": same_second})
        first, second = reads.recent("src-x", limit=2), reads.recent("src-x", limit=2, skip=2)
        self.assertEqual((2, 1), (len(first), len(second)))
        reads.record({"link": "src-x", "lookup": "outages", "outcome": "ok", "session": "token glpat-" + "A1b2C3d4E5f6G7h8I9j0"})
        self.assertNotIn("A1b2C3d4E5f6G7h8I9j0", json.dumps(reads.recent("src-x")))

    def setUp_link_again(self):
        """The link as the test began: polled, credential typed, checked read-only, the lookup on."""

        sources.set_enabled(self.link, True)
        lookups.set_state(self.link, "outages", "on", by="keeper (server page)")
        sources.set_credential(self.link, TOKEN)
        sources.poll_one(self.store, sources.link(self.link))
        rights.attest(self.link, rights.READ_ONLY, "Its role is global-read in the system's own user list.",
                      by="agent codex")
        self.fake.requests.clear()

    def test_only_the_server_reads_live(self):
        other = Store.open(Path(self.temporary.name) / "plain.db")
        self.addCleanup(other.close)
        with self.assertRaises(SourceError):
            lookups.ask(other, {"link": "LibreNMS", "lookup": "outages", "record": "vault-node"}, agent="codex")
        self.assertFalse(sources.serves_reads(other))

    def test_the_page_shows_what_can_be_asked_and_the_reads(self):
        self.ask(record="vault-node")
        [shown] = sources.overview()
        self.assertEqual(["outages"], [entry["lookup"] for entry in shown["lookups"]])
        self.assertTrue(shown["lookups"][0]["runs"])
        self.assertEqual("ok", shown["reads"][0]["outcome"])
        self.assertEqual({"ok": 1}, shown["read_counts"])


class ServerRouteTests(unittest.TestCase):
    """The read route on a running server, asked by a connected agent with its own key."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / "home"
        environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.fake = OutagesLibreNMS()
        self.addCleanup(self.fake.close)
        self.server = KnowItAll2Server(self.home, port=0)
        thread = threading.Thread(target=self.server.serve, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.stop(), thread.join(timeout=5)))
        store = self.server.open()
        try:
            made = accounts.new_join_code(store, "Laptop - Codex", now=self.server.clock())
            item = sources.add("librenms", self.fake.url, "Lab LibreNMS")
            sources.set_credential(item["id"], TOKEN)
            sources.set_plan(store, item["id"], librenms.CONNECTOR.suggested_plan())
            rights.attest(item["id"], rights.READ_ONLY, "Its role is global-read in the system's own user list.",
                          by="agent codex")
        finally:
            store.close()
        self.client = RemoteClient(f"http://127.0.0.1:{self.server.port}", agent="codex", computer="laptop",
                                   timeout=80)
        self.client.join(made["code"])

    def test_a_connected_agent_reads_with_its_own_key_and_is_logged_as_itself(self):
        offered = self.client.lookups()
        self.assertEqual("outages", offered[0]["lookup"])
        found = self.client.read({"link": "LibreNMS", "lookup": "outages", "record": "vault-node", "days": 7,
                                  "session": "s-1"})
        self.assertEqual(2, found["data"]["count"])
        [logged] = reads.recent()
        self.assertEqual(("codex", "laptop", "Laptop - Codex", "s-1"),
                         (logged["agent"], logged["computer"], logged["connection"], logged["session"]))
        with self.assertRaises(RemoteError) as refused:
            self.client.read({"link": "LibreNMS", "lookup": "outages", "system": "vault-node"})
        self.assertEqual(409, refused.exception.status)
        stranger = RemoteClient(f"http://127.0.0.1:{self.server.port}", key="not-a-key", agent="codex")
        with self.assertRaises(RemoteError) as unknown:
            stranger.read({"link": "LibreNMS", "lookup": "outages", "record": "vault-node"})
        self.assertEqual(401, unknown.exception.status)

    def test_no_other_agents_key_is_used_for_a_read(self):
        from knowitall2.connected import Connection

        connection = Connection(f"http://127.0.0.1:{self.server.port}", {"claude-code": "k1"})
        self.assertIsNone(connection.key_for("codex", exact=True))
        self.assertEqual(("claude-code", "k1"), connection.key_for("codex"))


class LearningTests(unittest.TestCase):
    def test_a_live_read_is_never_learned_from_whatever_wraps_it(self):
        for command in ("knowitall2 source read LibreNMS outages --record vault-node",
                        "ssh host 'sudo docker exec app python -B -m knowitall2 source read LibreNMS outages "
                        "--record x' | tail -5",
                        "python -m knowitall2 source read librenms outages --system a || echo failed"):
            with self.subTest(command):
                self.assertIsNone(transcripts._tool_event("Bash", {"command": command}, "went down at 10:00"))
        self.assertIsNone(transcripts._tool_event("Bash", {"command": "cat out.txt"},
                                                  lookups.MARKER + "\n{}"))
        self.assertIsNone(transcripts._tool_event("Bash", {"command": 'knowitall2 "source" "read" LibreNMS outages'},
                                                  "x"))
        self.assertIsNone(transcripts._codex_event({"type": "CommandExecution", "command": [
            "bash", "-lc", "python -m knowitall2 source read LibreNMS outages --record x | head -3"],
            "aggregated_output": "went down", "exit_code": 0}))
        self.assertIsNotNone(transcripts._tool_event("Bash", {"command": "knowitall2 source list"}, "links"))
        self.assertEqual(transcripts._LIVE_READ_MARKER, lookups.MARKER)


if __name__ == "__main__":
    unittest.main()
