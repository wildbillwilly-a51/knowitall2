"""What a link's account may do (docs/live-reads-plan.md, 3a-1): vCenter's own answer, an agent's check of a system
that cannot say, the record's binding to the link as it is, and who changed each link. Synthetic servers only: the
repository is public."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

import _support  # noqa: F401  (puts src on the path)
from test_source_evidence import FakeVCenter

from knowitall2 import sources
from knowitall2.mcp_server import _sources
from knowitall2.memory import Memory
from knowitall2.paths import database_path
from knowitall2.server import admin_routes
from knowitall2.sources import recipe, rights
from knowitall2.sources.http import HttpClient, SourceError
from knowitall2.store import Store

VI = "/sdk/vim25/8.0.3.0"
READ_ONLY_ROLE = {"_typeName": "AuthorizationRole", "roleId": -2, "system": True, "name": "ReadOnly",
                  "privilege": ["System.Anonymous", "System.Read", "System.View"]}
# As vCenter 8.0.3 answers it: VI/JSON leaves out the empty privilege list.
NO_ACCESS_ROLE = {"_typeName": "AuthorizationRole", "roleId": -5, "system": True, "name": "NoAccess",
                  "info": {"label": "No access"}}
ADMIN_ROLE = {"_typeName": "AuthorizationRole", "roleId": -1, "system": True, "name": "Admin",
              "privilege": ["System.Anonymous", "System.Read", "System.View", "VirtualMachine.Interact.PowerOff",
                            "Datastore.Delete"]}
SESSION = "synthetic-session-0001"


class RightsVCenter(FakeVCenter):
    """The fake vCenter, also answering the VI/JSON property reads a rights check makes, and its sign-in."""

    def __init__(self):
        super().__init__()
        self.roles = {"Folder/group-d1": [-2], "VirtualMachine/vm-1": [-2], "VirtualMachine/vm-2": [-2],
                      "HostSystem/host-1": [-2], "Datastore/datastore-1": [-2], "Network/network-1": [-2],
                      "DistributedVirtualPortgroup/dvportgroup-1": [-2]}
        self.networks = [{"network": "network-1", "name": "LAN", "type": "STANDARD_PORTGROUP"},
                         {"network": "dvportgroup-1", "name": "Storage", "type": "DISTRIBUTED_PORTGROUP"}]
        self.vi = True
        self.extra_roles = []
        self.reads = []
        handler = self.server.RequestHandlerClass
        original = handler.do_GET
        outer = self

        def do_GET(request):
            path = urlsplit(request.path).path
            outer.reads.append(path)
            if path == "/api/vcenter/datastore":
                return request.reply(200, [{"datastore": "datastore-1", "name": "ds1", "type": "VMFS"}])
            if path == "/api/vcenter/network":
                return request.reply(200, outer.networks)
            if path.startswith(VI + "/"):
                if not outer.vi:
                    return request.reply(404, {})
                rest = path[len(VI) + 1:]
                if rest == "SessionManager/SessionManager/currentSession":
                    return request.reply(200, {"_typeName": "UserSession", "userName": "EXAMPLE.NET\\reader",
                                               "fullName": "reader"})
                if rest == "ServiceInstance/ServiceInstance/content":
                    return request.reply(200, {"_typeName": "ServiceContent", "rootFolder": {
                        "_typeName": "ManagedObjectReference", "type": "Folder", "value": "group-d1"}})
                if rest == "AuthorizationManager/AuthorizationManager/roleList":
                    return request.reply(200, [NO_ACCESS_ROLE, READ_ONLY_ROLE, ADMIN_ROLE, *outer.extra_roles])
                if rest.endswith("/effectiveRole"):
                    found = outer.roles.get(rest[:-len("/effectiveRole")])
                    return request.reply(200, found) if found is not None else request.reply(404, {})
            return original(request)

        def do_POST(request):
            if urlsplit(request.path).path == "/api/session":
                return request.reply(201, SESSION)
            return request.reply(404, {})

        handler.do_GET = do_GET
        handler.do_POST = do_POST


class VCenterCheckTests(unittest.TestCase):
    def setUp(self):
        self.fake = RightsVCenter()
        self.addCleanup(self.fake.close)

    def check(self):
        return rights.vcenter(HttpClient(self.fake.url, auth={"type": "none"}))

    def test_a_read_only_role_everywhere_is_read_only_and_says_what_it_covered(self):
        found = self.check()
        self.assertEqual(rights.READ_ONLY, found["status"])
        self.assertEqual("EXAMPLE.NET\\reader", found["user"])
        self.assertEqual("the root folder and 2 VMs, 1 hosts, 1 datastores, 2 networks", found["coverage"])
        self.assertIn("not seen", found["detail"])   # a grant on an object not listed is not claimed
        # Every object it covers was asked, a distributed port group by its own type.
        self.assertIn(f"{VI}/DistributedVirtualPortgroup/dvportgroup-1/effectiveRole", self.fake.reads)

    def test_more_on_a_single_vm_than_on_the_root_can_change_things(self):
        self.fake.roles["VirtualMachine/vm-2"] = [-1]
        found = self.check()
        self.assertEqual(rights.CAN_CHANGE, found["status"])
        self.assertIn("VirtualMachine.Interact.PowerOff", found["detail"])
        self.assertIn("Admin", found["detail"])

    def test_what_cannot_be_read_is_never_called_read_only(self):
        for spoil in ("vi", "role", "network", "unnamed"):
            with self.subTest(spoil):
                fake = RightsVCenter()
                self.addCleanup(fake.close)
                if spoil == "vi":
                    fake.vi = False   # an older vCenter: no VI/JSON
                elif spoil == "role":
                    del fake.roles["HostSystem/host-1"]
                elif spoil == "network":
                    fake.networks.append({"network": "x-1", "name": "odd", "type": "SOMETHING_NEW"})
                else:
                    fake.roles["Datastore/datastore-1"] = [7]   # a role the role list does not name
                with self.assertRaises(SourceError):
                    rights.vcenter(HttpClient(fake.url, auth={"type": "none"}))

    def test_a_role_listed_without_privileges_counts_only_if_it_is_no_access_or_not_held(self):
        # vCenter's own NoAccess role comes without its (empty) list: that is a complete answer.
        self.fake.extra_roles.append({"_typeName": "AuthorizationRole", "roleId": 1001, "system": False,
                                      "name": "Custom"})
        self.assertEqual(rights.READ_ONLY, self.check()["status"])
        self.fake.roles["VirtualMachine/vm-2"] = [-5]
        self.assertEqual(rights.READ_ONLY, self.check()["status"])
        # A role the account holds whose privileges are not given is never taken as none.
        self.fake.roles["VirtualMachine/vm-2"] = [1001]
        with self.assertRaises(SourceError):
            self.check()

    def test_an_incomplete_answer_with_status_200_is_never_read_only(self):
        broken = {
            "no user": ("SessionManager/SessionManager/currentSession", {"_typeName": "UserSession"}),
            "role without privileges": ("AuthorizationManager/AuthorizationManager/roleList",
                                        [{"roleId": -2, "name": "ReadOnly"}]),
            "not a list": ("AuthorizationManager/AuthorizationManager/roleList", {"roles": []}),
            "no effective role": ("VirtualMachine/vm-1/effectiveRole", []),
        }
        for name, (rest, body) in broken.items():
            with self.subTest(name):
                fake = RightsVCenter()
                self.addCleanup(fake.close)
                original = fake.server.RequestHandlerClass.do_GET

                def answer(request, rest=rest, body=body, original=original):
                    if urlsplit(request.path).path == f"{VI}/{rest}":
                        return request.reply(200, body)
                    return original(request)

                fake.server.RequestHandlerClass.do_GET = answer
                with self.assertRaises(SourceError):
                    rights.vcenter(HttpClient(fake.url, auth={"type": "none"}))
        fake = RightsVCenter()
        self.addCleanup(fake.close)
        original = fake.server.RequestHandlerClass.do_GET

        def unnamed_vm(request):
            if urlsplit(request.path).path == "/api/vcenter/vm":
                return request.reply(200, [{"name": "no id"}])
            return original(request)

        fake.server.RequestHandlerClass.do_GET = unnamed_vm
        with self.assertRaises(SourceError):
            rights.vcenter(HttpClient(fake.url, auth={"type": "none"}))


class LinkRightsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        environment.start()
        self.addCleanup(environment.stop)
        self.fake = RightsVCenter()
        self.addCleanup(self.fake.close)
        self.store = Store.open(database_path())
        self.addCleanup(self.store.close)
        self.memory = Memory(self.store, agent="codex")

    def vcenter_link(self):
        item = sources.add("http", self.fake.url, "Lab vCenter", "vcenter")
        sources.set_credential(item["id"], "reader@example.net:not-a-real-password")
        return item["id"]

    def api_link(self):
        item = sources.add("http", self.fake.url + "/nms", "Lab NMS", {"type": "header", "name": "X-Auth-Token"})
        sources.set_credential(item["id"], "synthetic-token-0001")
        return item["id"]

    def test_kept_answer_holds_only_for_the_link_as_it_was_checked(self):
        link_id = self.vcenter_link()
        self.assertEqual(rights.UNKNOWN, rights.current(sources.link(link_id))["status"])
        record = rights.check(link_id)
        self.assertEqual(("read_only", "system"), (record["status"], record["how"]))
        self.assertEqual(rights.READ_ONLY, rights.current(sources.link(link_id))["status"])
        # Another credential typed in: what the account may do is not known any more.
        sources.set_credential(link_id, "someone-else@example.net:other")
        found = rights.current(sources.link(link_id))
        self.assertEqual((rights.UNKNOWN, rights.READ_ONLY), (found["status"], found["was"]))
        rights.check(link_id)
        # Another sign-in, or another credential source, also makes it unknown.
        sources.set_credential_source(link_id, {"from": "env", "name": "SYNTHETIC_VAR", "username": "reader"})
        self.assertEqual(rights.UNKNOWN, rights.current(sources.link(link_id))["status"])

    def test_a_check_that_cannot_finish_leaves_the_rights_unknown_not_the_last_answer(self):
        link_id = self.vcenter_link()
        rights.check(link_id)
        self.fake.vi = False
        record = rights.check(link_id)
        self.assertEqual((rights.UNKNOWN, True), (record["status"], record["failed"]))
        self.assertEqual(rights.UNKNOWN, rights.current(sources.link(link_id))["status"])

    def test_an_answer_for_a_link_that_changed_meanwhile_is_not_kept(self):
        link_id = self.vcenter_link()
        original = sources.run_in_worker

        def changed_while_reading(item, operation, seconds, **extra):
            found = original(item, operation, seconds, **extra)
            sources.set_credential(link_id, "replaced@example.net:other")
            return found

        with mock.patch.object(sources, "run_in_worker", changed_while_reading), self.assertRaises(SourceError):
            rights.check(link_id)
        self.assertIsNone(sources.link(link_id).get("rights"))

    def test_a_check_waits_its_turn_behind_a_poll(self):
        link_id = self.vcenter_link()
        with sources._Lock() as held:
            self.assertTrue(held.held)
            with self.assertRaises(SourceError):
                rights.check(link_id)
        self.assertEqual(rights.READ_ONLY, rights.check(link_id)["status"])

    def test_a_system_check_runs_when_due_from_the_poll_loop(self):
        link_id = self.vcenter_link()
        self.assertFalse(rights.due(sources.link(link_id)))   # not linked yet: nothing to check
        sources._update(link_id, plan={"interval_minutes": 60})
        self.assertTrue(rights.due(sources.link(link_id)))
        sources._check_rights()
        item = sources.link(link_id)
        self.assertEqual(rights.READ_ONLY, item["rights"]["status"])
        self.assertFalse(rights.due(item))
        self.assertTrue(rights.due(item, time.time() + rights.RECHECK_SECONDS + 1))
        # One that could not finish is asked again within the hour.
        self.fake.vi = False
        rights.check(link_id)
        self.assertFalse(rights.due(sources.link(link_id)))
        self.assertTrue(rights.due(sources.link(link_id), time.time() + rights.RETRY_SECONDS + 1))

    def test_an_agent_records_its_check_of_a_system_that_cannot_say(self):
        link_id = self.api_link()
        with self.assertRaises(SourceError):
            rights.check(link_id)   # the system cannot say
        with self.assertRaises(SourceError):
            rights.attest(link_id, rights.READ_ONLY, "looks fine", by="agent codex")   # says nothing checked
        with self.assertRaises(SourceError):
            rights.attest(link_id, rights.READ_ONLY, "The account's role is global-read in its user list.", by=" ")
        record = rights.attest(link_id, rights.READ_ONLY,
                               "The account's role is global-read in the system's own user list (Settings, Users).",
                               by="agent codex")
        self.assertEqual(("read_only", "agent", "agent codex"), (record["status"], record["how"], record["by"]))
        self.assertIn("checked by agent codex", rights.describe(rights.current(sources.link(link_id))))
        self.assertFalse(rights.due(sources.link(link_id)))   # nothing for KnowItAll2 to ask
        # It is void once the link's credential changes, like a system's answer.
        sources.set_credential(link_id, "synthetic-token-0002")
        self.assertEqual(rights.UNKNOWN, rights.current(sources.link(link_id))["status"])

    def test_where_the_system_can_say_its_answer_is_the_only_one_kept(self):
        link_id = self.vcenter_link()
        with self.assertRaises(SourceError):
            rights.attest(link_id, rights.READ_ONLY, "The account holds ReadOnly at the root in vCenter.",
                          by="agent codex")
        self.fake.roles["VirtualMachine/vm-1"] = [-1]
        self.assertEqual(rights.CAN_CHANGE, rights.check(link_id)["status"])

    @mock.patch.dict(os.environ, {"SYNTHETIC_TOKEN": "synthetic-token-0003"})
    def test_each_change_says_who_made_it_and_never_shows_a_credential(self):
        link_id = self.api_link()
        sources.set_scope(link_id, "lab", by="agent claude-code")
        sources.set_credential_source(link_id, {"from": "env", "name": "SYNTHETIC_TOKEN"}, by="agent codex")
        sources.queue_plan(link_id, {"recipe": 1, "label": "Lab NMS", "requests": [{"name": "items", "path": "/items", "format": "json", "items": "$"}],
                                     "records": [{"set": "items", "from": "items", "kind": "device",
                                                  "key": "{id}", "name": "{name}"}]}, by="agent codex")
        self.assertEqual("agent codex", sources.link(link_id)["pending_by"])
        rights.attest(link_id, rights.CAN_CHANGE, "The account is in the system's admin group (its Users page).",
                      by="agent codex")
        changes = sources.link(link_id)["changes"]
        self.assertEqual(["the command line", "the command line", "agent claude-code", "agent codex", "agent codex"],
                         [entry["by"] for entry in changes])
        self.assertIn("link added", changes[0]["what"])
        self.assertIn("SYNTHETIC_TOKEN", changes[3]["what"])
        shown = json.dumps(sources.overview())
        self.assertNotIn("synthetic-token-0001", shown)
        [link] = sources.overview()
        self.assertEqual("can_change", link["rights"]["status"])
        self.assertEqual("agent codex", link["changes"][0]["by"])   # newest first
        self.assertEqual(link, admin_routes._linked_sources()[0])

    def test_a_plan_saved_by_its_first_poll_names_who_queued_it(self):
        link_id = self.vcenter_link()
        plan = json.loads((Path(__file__).resolve().parents[1] / "docs" / "recipes" / "vcenter.json")
                          .read_text(encoding="utf-8"))
        sources.queue_plan(link_id, plan, by="agent codex")
        report = sources.poll_one(self.store, sources.link(link_id))
        self.assertIsNone(report.error, report.describe())
        item = sources.link(link_id)
        self.assertIsNone(item.get("pending_by"))
        self.assertEqual("agent codex", item["changes"][-1]["by"])
        self.assertIn("plan saved", item["changes"][-1]["what"])

    def test_the_agent_tool_records_a_check_under_the_agents_name(self):
        link_id = self.api_link()
        answer = _sources(self.memory, {"action": "rights", "id": link_id, "rights": "read_only",
                                        "evidence": "Its role is global-read in the system's own user list."},
                          Path("."))
        self.assertIn("checked by agent codex", answer)
        self.assertIn("read-only", _sources(self.memory, {"action": "rights", "id": link_id}, Path(".")))

    def test_changing_a_link_and_changing_it_back_does_not_revive_the_old_answer(self):
        link_id = self.vcenter_link()
        with mock.patch.dict(os.environ, {"SYNTHETIC_A": "reader@example.net:pw-a", "SYNTHETIC_B": "x@example.net:b"}):
            sources.set_credential_source(link_id, {"from": "env", "name": "SYNTHETIC_A"})
            rights.check(link_id)
            sources.set_credential_source(link_id, {"from": "env", "name": "SYNTHETIC_B"})
            sources.set_credential_source(link_id, {"from": "env", "name": "SYNTHETIC_A"})
            self.assertEqual(rights.UNKNOWN, rights.current(sources.link(link_id))["status"])

    def test_an_address_that_differs_only_in_its_paths_case_is_another_link(self):
        item = sources.link(self.api_link())
        self.assertNotEqual(rights.bound(item), rights.bound({**item, "url": item["url"].replace("/nms", "/NMS")}))
        self.assertEqual(rights.bound(item), rights.bound({**item, "url": item["url"].upper().replace("/NMS", "/nms")}))

    def test_another_credential_from_the_same_place_makes_the_rights_unknown(self):
        # A password manager or variable can start giving another account's credential, or a replaced token,
        # without the link changing: the next read notices, and the account is checked again.
        link_id = self.vcenter_link()
        with mock.patch.dict(os.environ, {"SYNTHETIC_CRED": "reader@example.net:pw-1"}):
            sources.set_credential_source(link_id, {"from": "env", "name": "SYNTHETIC_CRED"})
            sources._update(link_id, plan={"interval_minutes": 60})
            rights.check(link_id)
            self.assertEqual(rights.READ_ONLY, rights.current(sources.link(link_id))["status"])
            os.environ["SYNTHETIC_CRED"] = "admin@example.net:pw-2"
            sources.probe(link_id, "/api/vcenter/host")
            item = sources.link(link_id)
            self.assertEqual(rights.UNKNOWN, rights.current(item)["status"])
            self.assertTrue(rights.due(item))
            self.assertTrue(sources.rights_due())
        # An agent's check is bound to the token it was made with, too.
        other = self.api_link()
        rights.attest(other, rights.READ_ONLY, "Its role is global-read in the system's own user list.",
                      by="agent codex")
        sources.set_credential(other, "synthetic-token-0009")
        self.assertEqual(rights.UNKNOWN, rights.current(sources.link(other))["status"])

    def test_no_secret_reaches_the_record_the_page_or_the_address(self):
        link_id = self.api_link()
        token = "glpat-" + "A1b2C3d4E5f6G7h8I9j0"
        rights.attest(link_id, rights.READ_ONLY, f"Its role is global-read; it signed in with token {token} ok.",
                      by=f"agent {token}")
        stored = json.dumps(sources.link(link_id))
        self.assertNotIn(token, stored)
        self.assertNotIn(token, json.dumps(sources.overview()))
        for address in ("https://user:secret@nms.example.net", "https://nms.example.net/api?key=secret"):
            with self.subTest(address), self.assertRaises(SourceError):
                sources.add("http", address, "Bad")
        self.assertEqual("https://nms.example.net:8443/api",
                         sources.shown_address("https://user:pw@NMS.example.net:8443/api?key=secret"))

    def test_a_rights_check_due_runs_even_when_no_poll_is_due(self):
        link_id = self.vcenter_link()
        sources._update(link_id, plan={"interval_minutes": 60})
        with mock.patch.object(sources, "due", return_value=[]):
            self.assertTrue(sources.rights_due())
            sources.poll_due(self.store)
        self.assertEqual(rights.READ_ONLY, rights.current(sources.link(link_id))["status"])
        self.assertFalse(sources.rights_due())

    def test_a_computer_connected_to_a_server_never_checks_a_link_itself(self):
        link_id = self.vcenter_link()
        sources._update(link_id, plan={"interval_minutes": 60})
        with mock.patch.object(sources, "polls_here", return_value=False),                 mock.patch.object(sources, "run_in_worker") as worker:
            self.assertFalse(sources.rights_due())
            self.assertFalse(rights.due(sources.link(link_id)))
            sources._check_rights()
            with self.assertRaises(SourceError):
                rights.check(link_id)
            worker.assert_not_called()
        self.assertIsNone(sources.link(link_id).get("rights"))

    def test_evidence_that_repeats_the_credential_is_refused(self):
        link_id = self.api_link()
        with self.assertRaises(SourceError):
            rights.attest(link_id, rights.READ_ONLY, "Signed in with synthetic-token-0001; its role is global-read.",
                          by="agent codex")

    def test_an_imported_or_named_address_never_shows_a_user_and_password(self):
        with self.assertRaises(SourceError):
            sources.import_link({"id": "src-0000cccc", "type": "http", "url": "https://u:p@nms.example.net",
                                 "auth": {"type": "none"}})
        self.assertEqual("nms.example.net", sources._host("https://u:p@nms.example.net/api"))
        link_id = self.api_link()
        sources._update(link_id, name="NMS at admin:hunter2@nms.example.net")
        [shown] = sources.overview()
        self.assertNotIn("hunter2", shown["name"])
        self.assertEqual(rights._key(), rights._key())   # made once, never replaced

    def test_by_goes_before_a_credential_command(self):
        from knowitall2.cli import build_parser

        parsed = build_parser().parse_args(["source", "credential", "src-00000000", "--by", "agent codex",
                                            "--command", "printer", "--by", "x"])
        self.assertEqual("agent codex", parsed.by)
        self.assertEqual(["printer", "--by", "x"], parsed.credential_command)   # after --command: the program's

    def test_asking_a_system_to_look_again_is_refused_like_any_change(self):
        for path in ("/api/v0/devices/{hostname}/discover", "/api/v0/devices/x/rediscover", "/hosts/rescan"):
            with self.subTest(path), self.assertRaises(SourceError):
                recipe.check_operation(path, {})
        # A next page the source names is checked before it is asked for.
        fake = self.fake
        original = fake.server.RequestHandlerClass.do_GET
        asked = []

        def paged(request):
            path = urlsplit(request.path).path
            asked.append(path)
            if path == "/items":
                data = json.dumps([{"id": 1, "name": "one"}]).encode("utf-8")
                request.send_response(200)
                request.send_header("Content-Type", "application/json")
                request.send_header("Content-Length", str(len(data)))
                request.send_header("Link", '</items/discover?page=2>; rel="next"')
                request.end_headers()
                request.wfile.write(data)
                return None
            return original(request)

        fake.server.RequestHandlerClass.do_GET = paged
        plan = recipe.CONNECTOR.check_plan({
            "recipe": 1, "label": "Paged", "requests": [{"name": "items", "path": "/items", "format": "json",
                                                        "items": "$", "pages": {"next": "link-header", "max": 3}}],
            "records": [{"set": "items", "from": "items", "kind": "device", "key": "{id}", "name": "{name}"}]})
        with self.assertRaises(SourceError):
            recipe.CONNECTOR.collect(HttpClient(fake.url, auth={"type": "none"}), plan)
        self.assertNotIn("/items/discover", asked)


if __name__ == "__main__":
    unittest.main()
