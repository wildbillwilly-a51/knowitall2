"""Questions agents add to linked systems (docs/live-reads-plan.md, 3a-3): checked as data, run as one GET for one
certain record, answered field by field, and never sent once anything changed. Synthetic servers and names only:
the repository is public."""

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
from test_source_evidence import RECIPE
from test_source_rights import RightsVCenter

from knowitall2 import sources, sync
from knowitall2.memory import Memory
from knowitall2.paths import database_path
from knowitall2.remote import RemoteClient, RemoteError
from knowitall2.server import accounts, open_store
from knowitall2.server.web import KnowItAll2Server
from knowitall2.sources import lookups, questions, reads, rights
from knowitall2.sources.http import SourceError

VM_POWER = {"summary": "A VM's name and first network card, as vCenter reports them now.", "set": "vms",
            "path": "/api/vcenter/vm/{key}",
            "fields": {"Name": {"path": "identity.name", "type": "text", "required": True},
                       "MAC": {"path": "nics.4000.mac_address", "type": "text"},
                       "Firmware": {"path": "boot.type", "type": "text"}}}


class QuestionVCenter(RightsVCenter):
    """The fake vCenter, whose session can be another account, and which notes each session closed."""

    def __init__(self):
        super().__init__()
        self.user = "EXAMPLE.NET\\reader"
        self.closed = 0
        self.refuse_close = False
        handler = self.server.RequestHandlerClass
        original = handler.do_GET
        outer = self

        def do_GET(request):
            if urlsplit(request.path).path.endswith("/SessionManager/SessionManager/currentSession"):
                outer.reads.append(urlsplit(request.path).path)
                return request.reply(200, {"_typeName": "UserSession", "userName": outer.user})
            return original(request)

        def do_DELETE(request):
            if outer.refuse_close:
                return request.reply(500, {})
            if urlsplit(request.path).path == "/api/session":
                outer.closed += 1
                return request.reply(200, {})
            return request.reply(404, {})

        handler.do_GET = do_GET
        handler.do_DELETE = do_DELETE


class Widgets:
    """A made-up product no KnowItAll2 code knows: a list of widgets, and each widget's health."""

    def __init__(self):
        self.health = {"w-1": {"status": "ok", "data": {"temperature": 41.5, "fans": 3, "healthy": True,
                                                        "since": 1765900000}},
                       "w-2": {"status": "ok", "data": {"temperature": "hot", "fans": 2, "healthy": False}}}
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path = urlsplit(self.path).path
                outer.requests.append(path)
                if self.headers.get("X-Key") != "synthetic-widget-key":
                    return self.reply(401, {})
                if path == "/api/widgets":
                    return self.reply(200, [{"id": "w-1", "name": "widget-one"}, {"id": "w-2", "name": "widget-two"}])
                if path.startswith("/api/widgets/") and path.endswith("/health"):
                    found = outer.health.get(path.split("/")[3])
                    return self.reply(200, found) if found else self.reply(404, {})
                return self.reply(404, {})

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


WIDGET_RECIPE = {"recipe": 1, "label": "Widgets", "requests": [
    {"name": "widgets", "path": "/api/widgets", "format": "json", "items": "$"}],
    "records": [{"set": "widgets", "from": "widgets", "kind": "device", "key": "{id}", "name": "{name}",
                 "identifiers": {"sysname": ["{name}"]}}]}
HEALTH = {"summary": "A widget's health now.", "set": "widgets", "path": "/api/widgets/{key}/health",
          "items": "data", "single": True, "expect": {"status": ["ok"]},
          "fields": {"Temperature (C)": {"path": "temperature", "type": "number", "required": True},
                     "Fans": {"path": "fans", "type": "integer", "required": True},
                     "Healthy": {"path": "healthy", "type": "boolean"},
                     "Since": {"path": "since", "type": "time"}}}


COUNTED = {"summary": "Ports.", "set": "widgets", "path": "/api/widgets/{key}/ports", "items": "ports",
           "single": False, "count": "count", "fields": {"Port": {"path": "name", "type": "text", "required": True}}}


def a_link(item_type="http", sets=("vms", "hosts")):
    return {"id": "src-x", "name": "Lab vCenter", "type": item_type,
            "plan": {"records": [{"set": name} for name in sets]}}


class CheckTests(unittest.TestCase):
    def test_a_question_is_one_get_of_the_records_own_key_with_typed_fields(self):
        checked = questions.check(a_link(), "vm_power", VM_POWER, built_in={})
        self.assertEqual(("fields", "vms", True, "$"), (checked["kind"], checked["set"], checked["single"],
                                                       checked["items"]))
        self.assertEqual({"path": "nics.4000.mac_address", "type": "text", "required": False},
                         checked["fields"]["MAC"])

    def test_anything_beyond_that_is_refused_with_what_to_fix(self):
        bad = {
            "no key": {"path": "/api/vcenter/vm"},
            "key inside a segment": {"path": "/api/vcenter/vm-{key}"},
            "two keys": {"path": "/api/{key}/vm/{key}"},
            "another template": {"path": "/api/{other}/vm/{key}"},
            "a query": {"path": "/api/vcenter/vm/{key}?x=1"},
            "climbing out": {"path": "/api/../vm/{key}"},
            "encoded": {"path": "/api/%2e%2e/{key}"},
            "a change": {"path": "/api/vcenter/vm/{key}/power/reset"},
            "another server": {"path": "http://elsewhere/{key}"},
            "unknown set": {"set": "datastores-elsewhere"},
            "secret field": {"fields": {"Token": {"path": "token", "type": "text"}}},
            "secret path": {"fields": {"Who": {"path": "session_id", "type": "text"}}},
            "untyped field": {"fields": {"Name": {"path": "name"}}},
            "unknown type": {"fields": {"Name": {"path": "name", "type": "list"}}},
            "no fields": {"fields": {}},
            "unknown key": {"method": "POST"},
            "condition on a list": {"expect": {"status": "ok"}},
            "nothing required": {"fields": {"MAC": {"path": "nics.4000.mac_address", "type": "text"}}},
            "a count for one object": {"count": "count"},
        }
        for name, change in bad.items():
            with self.subTest(name), self.assertRaises(SourceError):
                questions.check(a_link(), "vm_power", {**VM_POWER, **change}, built_in={})
        for name in ("outages", "x", "Vm", "vm-power"):
            with self.subTest(name), self.assertRaises(SourceError):
                questions.check(a_link(), name, VM_POWER, built_in={"outages": {}})
        with self.assertRaises(SourceError):
            questions.check(a_link("vmware"), "vm_power", VM_POWER, built_in={})


class ShapeTests(unittest.TestCase):
    def setUp(self):
        self.health = questions.check(a_link(sets=("widgets",)), "health", HEALTH, built_in={})

    def test_an_answer_is_shown_field_by_field(self):
        found = questions.shape(self.health, {"status": "ok", "data": {"temperature": 40, "fans": 3,
                                                                       "since": 1765900000}})
        self.assertEqual([{"Temperature (C)": 40, "Fans": 3, "Healthy": None, "Since": "2025-12-16T15:46:40Z"}],
                         found["items"])
        self.assertEqual((1, ["Healthy"]), (found["count"], found["not_reported"]))

    def test_a_malformed_answer_is_never_shown_as_none(self):
        for answer in ({"status": "error", "data": {"temperature": 1, "fans": 1}},
                       {"data": {"temperature": 1, "fans": 1}},
                       {"status": "ok"}, {"status": "ok", "data": []},
                       {"status": "ok", "data": {"fans": 1}},
                       {"status": "ok", "data": {"temperature": "hot", "fans": 1}},
                       {"status": "ok", "data": {"temperature": 1, "fans": 1.5}},
                       {"status": "ok", "data": {"temperature": 1, "fans": True}},
                       {"status": "ok", "data": {"temperature": None, "fans": 1}},
                       {"status": "ok", "data": {"temperature": 1, "fans": 1, "healthy": "yes"}},
                       {"status": "ok", "data": {"temperature": 1, "fans": 1, "since": "unknown"}},
                       {"status": "ok", "data": {"temperature": 1, "fans": 1, "since": "2026-02-31T99:99:99Z"}}):
            with self.subTest(answer), self.assertRaises(SourceError):
                questions.shape(self.health, answer)

    def test_a_list_is_counted_whole_and_shown_capped(self):
        listed = questions.check(a_link(sets=("widgets",)), "ports", {
            "summary": "Ports.", "set": "widgets", "path": "/api/widgets/{key}/ports", "items": "ports",
            "fields": {"Port": {"path": "name", "type": "text", "required": True}}}, built_in={})
        found = questions.shape(listed, {"ports": [{"name": f"p{index}" * 200} for index in range(70)]})
        self.assertEqual((70, 50, ["Port"]), (found["count"], found["shown"], found["cut"]))
        self.assertEqual(questions.MAX_TEXT, len(found["items"][0]["Port"]))
        with self.assertRaises(SourceError):
            questions.shape(listed, {"ports": [{"name": "p1"}, "p2"]})

    def test_a_list_must_hold_as_many_items_as_it_says(self):
        counted = questions.check(a_link(sets=("widgets",)), "ports", COUNTED, built_in={})
        self.assertEqual(0, questions.shape(counted, {"count": 0, "ports": []})["count"])
        self.assertEqual(1, questions.shape(counted, {"ports": [{"name": "p1"}]})["count"])   # no count given
        for answer in ({"count": 4, "ports": []}, {"count": "1", "ports": [{"name": "p"}]}):
            with self.subTest(answer), self.assertRaises(SourceError):
                questions.shape(counted, answer)


class Home(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / "server-home"
        self.home.mkdir(parents=True)
        environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)


class VCenterQuestionTests(Home):
    def setUp(self):
        super().setUp()
        self.fake = QuestionVCenter()
        self.addCleanup(self.fake.close)
        self.store = open_store(database_path())
        self.addCleanup(self.store.close)
        sync.set_tracking(self.store, True)
        self.memory = Memory(self.store, agent="codex")
        item = sources.add("http", self.fake.url, "Lab vCenter", "vcenter")
        sources.set_credential(item["id"], "reader@example.net:not-a-real-password")
        sources.set_plan(self.store, item["id"], json.loads(RECIPE.read_text(encoding="utf-8")))
        self.link = item["id"]
        self.assertEqual(rights.READ_ONLY, rights.check(self.link)["status"])
        questions.define(self.link, "vm_power", VM_POWER, by="agent codex")
        self.fake.reads.clear()
        self.fake.closed = 0

    def ask(self, **request):
        request = {"link": "vCenter", "lookup": "vm_power", **request}
        return lookups.ask(self.store, request, agent="codex", session="test")

    def test_an_agents_question_reads_one_vm_and_closes_its_session(self):
        found = self.ask(name="camera-box")
        self.assertEqual([{"Name": "camera-box", "MAC": "00:50:56:00:00:38", "Firmware": None}], found["data"]["items"])
        self.assertEqual(["Firmware"], found["data"]["not_reported"])
        self.assertEqual(VM_POWER["summary"], found["data"]["summary"])
        session = "/sdk/vim25/8.0.3.0/SessionManager/SessionManager/currentSession"
        self.assertEqual([session, "/api/vcenter/vm/vm-1"], self.fake.reads)   # who it is, then the question
        self.assertEqual(1, self.fake.closed)
        [logged] = reads.recent(self.link)
        self.assertEqual(("ok", "vm_power", 1), (logged["outcome"], logged["lookup"], logged["items"]))

    def test_recall_names_the_questions_that_work_for_what_it_shows(self):
        lookups._hint_cache.clear()
        rows = {row["name"]: row for row in self.store.observations(origin=self.link)}
        line, note = lookups.hints(self.store, [rows["camera-box"], rows["hv-a.example.net"]], agent="codex")
        self.assertIn("last few minutes", note)
        self.assertIn("camera-box in Lab vCenter: vm_power", line)   # the host has no question of its own
        self.assertIn(f"record {rows['camera-box']['id']!r}", line)   # exactly this record
        found = self.ask(record=rows["camera-box"]["id"])   # as the hint says to ask
        self.assertEqual("camera-box", found["data"]["items"][0]["Name"])
        answer = self.memory.recall("camera-box")
        self.assertIn("What can be asked of them live now", answer)
        lookups.set_state(self.link, "vm_power", "off", by="keeper (server page)")
        lookups._hint_cache.clear()
        self.assertEqual([], lookups.hints(self.store, [rows["camera-box"]], agent="codex"))

    def test_a_hint_needs_a_current_record_and_a_server_that_names_the_record_set(self):
        rows = {row["name"]: row for row in self.store.observations(origin=self.link)}
        camera = rows["camera-box"]
        lookups._hint_cache.clear()
        self.assertEqual(2, len(lookups.hints(self.store, [camera], agent="codex")))
        lookups._hint_cache.clear()   # a record the link's last poll no longer reports gets none
        self.assertEqual([], lookups.hints(self.store, [dict(camera, gone_at="2026-12-20T00:00:00Z")], agent="codex"))
        # A server older than this change sends no record set: a question about VMs is not guessed to fit a host.
        older = [{key: value for key, value in entry.items() if key != "record_set"}
                 for entry in lookups.offered(sources.link(self.link))]
        with mock.patch.object(lookups, "_offered_now", return_value=older):
            self.assertEqual([], lookups.hints(self.store, [camera], agent="codex"))
        newer = lookups.offered(sources.link(self.link))
        with mock.patch.object(lookups, "_offered_now", return_value=newer):
            self.assertEqual(2, len(lookups.hints(self.store, [camera, rows["hv-a.example.net"]], agent="codex")))

    def test_recall_shows_the_hint_note_apart_from_the_hints(self):
        lookups._hint_cache.clear()
        answer = self.memory.recall("camera-box")
        self.assertIn("\n(Offered as of the last few minutes", answer)
        self.assertNotIn("- (Offered", answer)

    def test_an_answer_about_now_carries_the_note_in_effect(self):
        from knowitall2.sources import expected

        self.assertNotIn("expected", self.ask(name="camera-box"))
        expected.apply(self.store, {"action": "expect", "link": "vCenter", "name": "camera-box",
                                    "reason": "A spare, powered on only for tests.",
                                    "evidence": "The owner wrote in the lab notes that it is a spare."},
                       by="agent codex", owner=False)
        found = self.ask(name="camera-box")
        self.assertEqual("camera-box", found["data"]["items"][0]["Name"])   # the answer itself as before
        self.assertEqual(("normally off", "agent codex"),
                         (found["expected"]["notes"][0]["state"], found["expected"]["notes"][0]["by"]))

    def test_a_question_is_only_about_its_own_record_set(self):
        with self.assertRaises(SourceError) as refused:
            self.ask(record="hv-a.example.net")   # a host, not a VM
        self.assertIn("reports no current record", str(refused.exception))
        self.assertEqual([], self.fake.reads)   # not even a sign-in

    def test_a_question_about_now_takes_no_window(self):
        with self.assertRaises(SourceError) as refused:
            self.ask(name="camera-box", days=1)
        self.assertIn("takes no days", str(refused.exception))
        self.assertEqual([], self.fake.reads)

    def test_a_session_vcenter_will_not_close_does_not_fail_the_read(self):
        self.fake.refuse_close = True
        found = self.ask(name="camera-box")
        self.assertEqual("camera-box", found["data"]["items"][0]["Name"])

    def test_the_same_question_removed_and_added_again_at_the_gate_is_not_sent(self):
        original = sources.run_in_worker

        def paused(item, operation, seconds, gate=None, **extra):
            def readded_then_checked():
                questions.undefine(self.link, "vm_power", by="agent other", rev=self.rev())
                questions.define(self.link, "vm_power", VM_POWER, by="agent other")
                gate()

            return original(item, operation, seconds, gate=readded_then_checked, **extra)

        with mock.patch.object(sources, "run_in_worker", paused), self.assertRaises(SourceError):
            self.ask(name="camera-box")
        self.assertNotIn("/api/vcenter/vm/vm-1", self.fake.reads)

    def test_a_session_that_is_another_account_asks_nothing(self):
        self.fake.user = "EXAMPLE.NET\\administrator"
        with self.assertRaises(SourceError) as refused:
            self.ask(name="camera-box")
        self.assertIn("not the account", str(refused.exception))
        self.assertNotIn("/api/vcenter/vm/vm-1", self.fake.reads)

    def test_a_question_changed_or_removed_at_the_gate_is_never_sent(self):
        original = sources.run_in_worker
        changes = {
            "removed": lambda: questions.undefine(self.link, "vm_power", by="agent other", rev=self.rev()),
            "changed": lambda: questions.define(self.link, "vm_power", {**VM_POWER, "summary": "Another."},
                                                by="agent other", rev=self.rev()),
            "turned off": lambda: lookups.set_state(self.link, "vm_power", "off", by="keeper (server page)"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                if "vm_power" not in lookups.declared(sources.link(self.link)):
                    questions.define(self.link, "vm_power", VM_POWER, by="agent codex")
                lookups.set_state(self.link, "vm_power", "on", by="keeper (server page)")
                self.fake.reads.clear()
                self.fake.closed = 0

                def paused(item, operation, seconds, gate=None, **extra):
                    def changed_then_checked():
                        change()
                        gate()

                    return original(item, operation, seconds, gate=changed_then_checked, **extra)

                with mock.patch.object(sources, "run_in_worker", paused), self.assertRaises(SourceError) as stopped:
                    self.ask(name="camera-box")
                self.assertIn("stopped", str(stopped.exception))
                self.assertIn("/sdk/vim25/8.0.3.0/SessionManager/SessionManager/currentSession", self.fake.reads)
                self.assertNotIn("/api/vcenter/vm/vm-1", self.fake.reads)   # signed in, asked nothing
                self.assertEqual(1, self.fake.closed)   # and closed the session it opened

    def rev(self):
        return sources.link(self.link)["lookup_defs"]["vm_power"]["rev"]

    def test_who_added_what_changes_are_safe_and_the_owners_choices_last(self):
        [entry] = [found for found in lookups.offered(sources.link(self.link)) if found["lookup"] == "vm_power"]
        self.assertEqual((False, 1, "agent codex", True), (entry["built_in"], entry["rev"], entry["added_by"],
                                                           entry["runs"]))
        with self.assertRaises(SourceError):   # a change names the revision it replaces
            questions.define(self.link, "vm_power", VM_POWER, by="agent other")
        with self.assertRaises(SourceError):
            questions.define(self.link, "vm_power", VM_POWER, by="agent other", rev=7)
        questions.define(self.link, "vm_power", {**VM_POWER, "summary": "Changed."}, by="agent other", rev=1)
        lookups.set_state(self.link, "vm_power", "off", by="keeper (server page)")
        with self.assertRaises(SourceError):   # a removal names the revision it removes
            questions.undefine(self.link, "vm_power", by="agent other")
        questions.undefine(self.link, "vm_power", by="agent other", rev=2)
        self.assertNotIn("vm_power", lookups.declared(sources.link(self.link)))
        questions.define(self.link, "vm_power", VM_POWER, by="agent third")
        again = sources.link(self.link)["lookup_defs"]["vm_power"]
        self.assertEqual((3, "agent third"), (again["rev"], again["added_by"]))   # revisions never repeat
        self.assertFalse(lookups.policy(sources.link(self.link), "vm_power")["runs"])   # still off
        notes = [entry["what"] for entry in sources.link(self.link)["changes"]]
        self.assertTrue({"question vm_power added (revision 1)", "question vm_power changed (revision 2)",
                         "question vm_power removed"} <= set(notes))

    def test_without_a_checked_user_a_vcenter_question_is_not_listed_as_working(self):
        sources.set_credential(self.link, "reader@example.net:not-a-real-password")   # rights not known now
        sources.poll_one(self.store, sources.link(self.link))
        lookups.set_state(self.link, "vm_power", "allow", by="keeper (server page)", rev=1)
        state = lookups.policy(sources.link(self.link), "vm_power")
        self.assertFalse(state["runs"])
        self.assertIn("user is not known", state["why"])
        [entry] = [found for found in lookups.offered(sources.link(self.link)) if found["lookup"] == "vm_power"]
        self.assertEqual((False, True), (entry["owner_exception"], entry["exception_kept"]))   # can be taken back
        sources.set_enabled(self.link, False)
        self.assertIn("not being polled", lookups.policy(sources.link(self.link), "vm_power")["why"])

    def test_an_owners_exception_is_for_the_revision_it_was_given_to(self):
        self.fake.roles["Folder/group-d1"] = [-1]   # the account can change things: only an exception runs it
        self.assertEqual(rights.CAN_CHANGE, rights.check(self.link)["status"])
        self.assertFalse(lookups.policy(sources.link(self.link), "vm_power")["runs"])
        with self.assertRaises(SourceError):   # the page must say which revision it allows
            lookups.set_state(self.link, "vm_power", "allow", by="keeper (server page)")
        lookups.set_state(self.link, "vm_power", "allow", by="keeper (server page)", rev=1)
        self.assertTrue(lookups.policy(sources.link(self.link), "vm_power")["runs"])
        questions.define(self.link, "vm_power", {**VM_POWER, "summary": "Other."}, by="agent x", rev=1)
        questions.define(self.link, "vm_power", VM_POWER, by="agent x", rev=2)   # the same question as allowed
        self.assertFalse(lookups.policy(sources.link(self.link), "vm_power")["runs"])
        [entry] = [found for found in lookups.offered(sources.link(self.link)) if found["lookup"] == "vm_power"]
        self.assertFalse(entry["owner_exception"])
        lookups.set_state(self.link, "vm_power", "remove", by="keeper (server page)", rev=3)
        self.assertNotIn("vm_power", lookups.declared(sources.link(self.link)))


class MadeUpProductTests(Home):
    """The framework test: a product no KnowItAll2 code knows gains a question, with no change to KnowItAll2."""

    def setUp(self):
        super().setUp()
        self.fake = Widgets()
        self.addCleanup(self.fake.close)
        self.store = open_store(database_path())
        self.addCleanup(self.store.close)
        item = sources.add("http", self.fake.url, "Widget Hub", {"type": "header", "name": "X-Key"})
        sources.set_credential(item["id"], "synthetic-widget-key")
        sources.set_plan(self.store, item["id"], WIDGET_RECIPE)
        self.link = item["id"]
        rights.attest(self.link, rights.READ_ONLY, "Its key is a viewer key in the hub's own key list.",
                      by="agent codex")
        questions.define(self.link, "health", HEALTH, by="agent codex")
        self.fake.requests.clear()

    def test_its_question_is_answered_and_a_malformed_answer_is_refused(self):
        found = lookups.ask(self.store, {"link": "Widget Hub", "lookup": "health", "record": "widget-one"},
                            agent="codex")
        self.assertEqual(41.5, found["data"]["items"][0]["Temperature (C)"])
        self.assertEqual(["/api/widgets/w-1/health"], self.fake.requests)
        with self.assertRaises(SourceError) as refused:
            lookups.ask(self.store, {"link": "Widget Hub", "lookup": "health", "record": "widget-two"},
                        agent="codex")
        self.assertIn("Temperature (C)", str(refused.exception))
        self.fake.health.pop("w-1")
        with self.assertRaises(SourceError) as missing:   # a 404 for the record's own key is not "none"
            lookups.ask(self.store, {"link": "Widget Hub", "lookup": "health", "record": "widget-one"},
                        agent="codex")
        self.assertIn("404", str(missing.exception))
        self.assertEqual({"ok": 1, "failed": 2}, reads.counts(self.link))


class ServerRouteTests(Home):
    """A connected agent adds and removes a question with its own key (the owner, 2026-12-21: any connected
    agent)."""

    def setUp(self):
        super().setUp()
        self.fake = Widgets()
        self.addCleanup(self.fake.close)
        self.server = KnowItAll2Server(self.home, port=0)
        thread = threading.Thread(target=self.server.serve, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.stop(), thread.join(timeout=5)))
        store = self.server.open()
        try:
            made = accounts.new_join_code(store, "Laptop - Codex", now=self.server.clock())
            item = sources.add("http", self.fake.url, "Widget Hub", {"type": "header", "name": "X-Key"})
            sources.set_credential(item["id"], "synthetic-widget-key")
            sources.set_plan(store, item["id"], WIDGET_RECIPE)
            rights.attest(item["id"], rights.READ_ONLY, "Its key is a viewer key in the hub's own key list.",
                          by="agent codex")
        finally:
            store.close()
        self.link = item["id"]
        self.client = RemoteClient(f"http://127.0.0.1:{self.server.port}", agent="codex", computer="laptop",
                                   timeout=80)
        self.client.join(made["code"])

    def test_a_connected_agent_adds_asks_and_removes_a_question(self):
        added = self.client.change_lookup({"action": "define", "link": "Widget Hub", "lookup": "health",
                                           "question": HEALTH})
        self.assertEqual(("codex on laptop", 1, True), (added["now"]["added_by"], added["now"]["rev"],
                                                        added["now"]["runs"]))
        found = self.client.read({"link": "Widget Hub", "lookup": "health", "record": "widget-one"})
        self.assertEqual(3, found["data"]["items"][0]["Fans"])
        with self.assertRaises(RemoteError) as stale:
            self.client.change_lookup({"action": "undefine", "link": "Widget Hub", "lookup": "health", "rev": 9})
        self.assertEqual(409, stale.exception.status)
        listed = next(entry for entry in self.client.lookups() if entry["lookup"] == "health")
        self.assertEqual(HEALTH["path"], listed["question"]["path"])   # as define takes it
        changed = self.client.change_lookup({"action": "define", "link": "Widget Hub", "lookup": "health",
                                             "question": {**listed["question"], "summary": "Health."}, "rev": 1})
        self.assertEqual(2, changed["now"]["rev"])
        removed = self.client.change_lookup({"action": "undefine", "link": "Widget Hub", "lookup": "health",
                                             "rev": 2})
        self.assertEqual("removed", removed["now"])
        stranger = RemoteClient(f"http://127.0.0.1:{self.server.port}", key="not-a-key", agent="codex")
        with self.assertRaises(RemoteError) as unknown:
            stranger.change_lookup({"action": "define", "link": "Widget Hub", "lookup": "health",
                                    "question": HEALTH})
        self.assertEqual(401, unknown.exception.status)
        self.assertNotIn("health", lookups.declared(sources.link(self.link)))


if __name__ == "__main__":
    unittest.main()
