"""The server's dashboard: computers' reports, the page under /dashboard/, and its read-only routes."""

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import _support  # noqa: F401  (keeps the journal out of the real data home)
from test_server_admin import PASSWORD, Browser

from knowitall2 import device, journal
from knowitall2.memory import Memory
from knowitall2.remote import RemoteClient, RemoteError
from knowitall2.server import devices, open_store
from knowitall2.server.web import KnowItAll2Server


def a_report(computer: str = "laptop", **changes) -> dict:
    report = {
        "computer": computer, "system": "Windows 10", "version": "0.14.0", "at": "2026-12-06T12:00:00Z",
        "health": {"items": [{"level": "problem", "text": "Learning stopped", "action": {"route": "#/learning",
                                                                                      "label": "Open", "hint": "Look"}}]},
        "sharing": None,
        "learning": {"enabled": True, "engine": "Claude", "engine_found": True, "running": True, "now": None,
                     "last_run": {"at": "2026-12-06T11:00:00Z", "kind": "learning", "outcome": "ok",
                                  "agent": "learner", "summary": "Read 2 chats", "details": {"big": "x"}},
                     "engines": [], "calls_today": 3, "calls_per_day": 60},
        "periods": {}, "memories": {"active": 5}, "questions": 0, "questions_in_progress": 0, "problems": [],
        "agents": [], "daily": [],
        "recent": [{"seq": 9, "at": "2026-12-06T11:59:00Z", "kind": "remember", "outcome": "saved", "agent": "codex",
                    "summary": "Saved a fact", "details": {}}],
        "stages": {"agents": {"projects": ["knowitall2"], "working_now": ["knowitall2"]},
                   "learns": {"chats": 2}, "remembers": {"added": 1, "tidied": 0},
                   "helps": {"briefing_hits": 4, "search_hits": 3, "searches": 5}, "waiting": {"ready": 7}},
    }
    report.update(changes)
    return report


class DashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / "home"
        self.server = KnowItAll2Server(self.home, port=0)
        self.thread = threading.Thread(target=self.server.serve, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.stop)
        self.browser = Browser(self.server.port)
        self.address = f"http://127.0.0.1:{self.server.port}"

    def sign_in(self) -> None:
        status, data, _ = self.browser.request("POST", "/admin/api/setup", {
            "username": "keeper", "new_password": PASSWORD, "setup_code": self.server.setup_code})
        self.assertEqual(status, 200, data)

    def agent(self, computer: str, agent: str = "codex") -> RemoteClient:
        status, made, _ = self.browser.request("POST", "/admin/api/agents/add", {"name": f"{computer} - {agent}"})
        self.assertEqual(status, 200, made)
        client = RemoteClient(self.address, agent=agent, computer=computer)
        client.join(made["code"])
        return client

    def test_the_page_is_the_apps_page_marked_as_the_servers(self) -> None:
        status, body, headers = self.browser.request("GET", "/dashboard")
        self.assertEqual((status, headers["Location"]), (302, "/dashboard/"))
        status, body, headers = self.browser.request("GET", "/dashboard/")
        self.assertEqual(status, 200)
        self.assertIn(b'<body data-place="server">', body)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        for path, kind in (("/dashboard/app.js", "text/javascript"), ("/dashboard/app.css", "text/css"),
                           ("/dashboard/icon.svg", "image/svg+xml")):
            status, _, headers = self.browser.request("GET", path)
            self.assertEqual(status, 200, path)
            self.assertTrue(headers["Content-Type"].startswith(kind), path)
        self.assertEqual(self.browser.request("GET", "/dashboard/nothing")[0], 404)

    def test_signed_out_visitors_see_nothing_and_signed_in_ones_only_read(self) -> None:
        self.sign_in()
        stranger = Browser(self.server.port)
        for path in ("/dashboard/api/overview", "/dashboard/api/computers", "/dashboard/api/memories",
                     "/dashboard/api/knowledge"):
            self.assertEqual(stranger.request("GET", path)[0], 401, path)
        status, data, _ = self.browser.request("POST", "/dashboard/api/memories", {})
        self.assertEqual(status, 405)
        self.assertIn("only reads", data["error"])
        self.assertEqual(self.browser.request("GET", "/dashboard/api/nothing")[0], 404)
        self.assertEqual(self.browser.request("GET", "/dashboard/api/ping")[1]["place"], "server")

    def test_a_computers_report_is_shown_by_computer(self) -> None:
        self.sign_in()
        codex = self.agent("laptop", "codex")
        claude = self.agent("laptop", "claude-code")
        self.agent("desktop", "codex")
        codex.report(a_report())
        claude.report(a_report(at="2026-12-06T12:05:00Z", recent=[]))
        overview = self.browser.request("GET", "/dashboard/api/overview")[1]
        self.assertEqual(overview["place"], "server")
        names = [item["name"] for item in overview["computers"]]
        self.assertEqual(names, ["desktop", "laptop"])
        desktop, laptop = overview["computers"]
        self.assertIsNone(desktop["learning"])
        self.assertEqual(len(laptop["agents"]), 2)
        self.assertTrue(laptop["active"])
        self.assertTrue(laptop["problem"])
        self.assertEqual(laptop["needs_you"], ["Learning stopped"])
        self.assertEqual(laptop["today"], {"projects": ["knowitall2"], "working_now": ["knowitall2"],
                                           "chats_read": 2, "added": 1, "looked_up": 7})
        self.assertNotIn("details", laptop["learning"]["last_run"])
        self.assertNotIn("report", laptop)
        status, one, _ = self.browser.request("GET", f"/dashboard/api/computers/{laptop['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(one["computer"]["report"]["learning"]["calls_today"], 3)
        self.assertEqual(laptop["id"], devices.device_id("laptop"))
        self.assertEqual(self.browser.request("GET", "/dashboard/api/computers/dev-000000000000")[0], 404)

    def test_reports_are_checked_for_shape_size_and_key(self) -> None:
        self.sign_in()
        client = self.agent("laptop")
        with self.assertRaises(RemoteError) as caught:
            client._json("POST", "/api/v1/report", {"report": "not a report"})
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(RemoteError) as caught:
            client.report(a_report(recent=[{"summary": "x" * 1000}] * 400))
        self.assertIn(caught.exception.status, (400, 413))
        stranger = RemoteClient(self.address, key="kia2_wrong", agent="codex")
        with self.assertRaises(RemoteError) as caught:
            stranger.report(a_report())
        self.assertEqual(caught.exception.status, 401)

    def test_the_shared_memory_is_read_through_the_apps_own_routes(self) -> None:
        from knowitall2 import catalog

        self.sign_in()
        store = open_store(self.home / "knowitall2.db")
        system_id = catalog.system_id_for("NAS")
        now = "2026-10-01T12:00:00Z"
        try:
            record = Memory(store, agent="codex").remember("The NAS is nas01.", subjects=["NAS"]).record
            store.upsert_system(system_id=system_id, name="NAS", area="Storage and backups",
                                kind="device", aliases=["nas01"], now=now)
            store.set_note(record.id, headline="The NAS name", system_id=system_id, facet="where",
                           written_by="catalog", now=now)
        finally:
            store.close()
        listing = self.browser.request("GET", "/dashboard/api/memories?q=NAS")[1]
        [item] = listing["items"]
        self.assertEqual(item["text"], "The NAS is nas01.")
        status, detail, _ = self.browser.request("GET", f"/dashboard/api/memories/{item['id']}")
        self.assertEqual((status, detail["memory"]["id"]), (200, item["id"]))
        self.assertEqual(self.browser.request("GET", "/dashboard/api/memories/k-missing")[0], 404)
        self.assertEqual(self.browser.request("GET", "/dashboard/api/projects")[0], 200)
        self.assertTrue(self.browser.request("GET", "/dashboard/api/knowledge")[1]["library"])
        search = self.browser.request("GET", "/dashboard/api/knowledge?search=nas01&match=names")[1]
        self.assertEqual([system_id], [result["id"] for result in search["entries"]])
        guide = self.browser.request("GET", f"/dashboard/api/knowledge/{system_id}?view=guide")[1]["guide"]
        self.assertEqual(record.id, guide["sections"][0]["passages"][0]["source"]["id"])
        self.assertEqual(self.browser.request("GET", "/dashboard/api/memories?kind=nonsense")[0], 400)


    def test_the_dashboard_asks_one_or_all_capable_computers_to_check_for_updates(self) -> None:
        self.sign_in()
        laptop, desktop, legacy, source = (self.agent(name) for name in ("laptop", "desktop", "legacy", "source"))
        laptop_report = a_report(version="0.15.0", update={"installed": True, "available": "0.16.0", "automatic": False})
        desktop_report = a_report("desktop", version="0.15.0", update={"installed": True, "checked_at": "2026-12-11T12:00:00Z"})
        laptop.report(laptop_report)
        desktop.report(desktop_report)
        legacy_report = a_report("legacy", version="0.14.10")
        legacy.report(legacy_report)
        source_report = a_report("source", version="0.15.0", update={"installed": False})
        source.report(source_report)
        overview = self.browser.request("GET", "/dashboard/api/overview")[1]
        self.assertEqual(overview["updates"], {"requestable": 2})
        by_name = {item["name"]: item["update"] for item in overview["computers"]}
        self.assertTrue(by_name["laptop"]["behind"])
        self.assertFalse(by_name["desktop"]["behind"])  # it did not find a release on its own channel
        self.assertFalse(by_name["legacy"]["reported"])
        self.assertTrue(by_name["source"]["reported"])
        self.assertFalse(by_name["source"]["installed"])
        path = "/dashboard/api/computers/update"
        self.assertEqual(Browser(self.server.port).request("POST", path, {"all": True})[0], 401)
        self.assertEqual(self.browser.request("POST", path, {"all": True}, form=False)[0], 403)
        self.assertEqual(self.browser.request("POST", path, {"all": True}, origin="https://elsewhere")[0], 403)
        self.assertEqual(self.browser.request("GET", path)[0], 405)
        for body in ({}, {"computer": None}, {"computer": "laptop"}, {"all": 1}, {"all": True, "computer": None}):
            self.assertEqual(self.browser.request("POST", path, body)[0], 400, body)
        self.assertEqual(self.browser.request("POST", path, {"computer": "dev-000000000000"})[0], 404)

        status, made, _ = self.browser.request("POST", path, {"computer": devices.device_id("laptop")})
        self.assertEqual(status, 200, made)
        self.assertEqual((made["request"]["computer"], made["request"]["requested_by"]), ("laptop", "keeper"))
        request_id = made["request"]["id"]
        self.assertEqual(laptop.report(laptop_report)["update"]["request"], request_id)
        self.assertEqual(desktop.report(desktop_report), {"ok": True})
        self.assertEqual(legacy.report(legacy_report), {"ok": True})
        computers = self.browser.request("GET", "/dashboard/api/computers")[1]
        self.assertEqual(computers["updates"], {"requestable": 1})
        laptop_now = next(item for item in computers["computers"] if item["name"] == "laptop")
        self.assertEqual(laptop_now["update"]["request"]["request"], request_id)
        self.assertFalse(laptop_now["update"]["confirm_locally"])
        laptop_path = f"/dashboard/api/computers/{devices.device_id('laptop')}"
        laptop_report["update"]["confirm_locally"] = True
        laptop.report(laptop_report)
        self.assertTrue(self.browser.request("GET", laptop_path)[1]["computer"]["update"]["confirm_locally"])

        # An acknowledgment clears the pending display and does not re-send the request.
        laptop_report["update"].update({"acted": [request_id], "last": {"ok": False, "detail": "offline"}})
        self.assertEqual(laptop.report(laptop_report), {"ok": True})
        update = self.browser.request("GET", laptop_path)[1]["computer"]["update"]
        self.assertIsNone(update["request"])
        self.assertEqual(update["last"]["detail"], "offline")

        everyone = self.browser.request("POST", path, {"all": True})[1]["request"]
        self.assertIsNone(everyone["computer"])
        self.assertEqual(desktop.report(desktop_report)["update"]["request"], everyone["id"])
        self.assertEqual(laptop.report(laptop_report)["update"]["request"], everyone["id"])
        self.assertEqual(legacy.report(legacy_report), {"ok": True})
        self.assertEqual(source.report(source_report), {"ok": True})

    def test_a_reported_version_that_is_not_one_is_not_believed(self) -> None:
        self.sign_in()
        self.agent("laptop").report(a_report(version="<b>9</b>", update={"available": "999999.0.0.0.0"}))
        laptop = self.browser.request("GET", "/dashboard/api/overview")[1]["computers"][0]["update"]
        self.assertIsNone(laptop["available"])
        self.assertNotEqual(laptop["version"], "<b>9</b>")

    def test_a_computers_page_follows_one_memory_it_learned(self) -> None:
        self.sign_in()
        self.agent("laptop")
        path = f"/dashboard/api/computers/{devices.device_id('laptop')}/trace"
        status, data, _ = self.browser.request("GET", path)
        self.assertEqual((status, data["example"]), (200, None))
        self.assertIn("Nothing laptop learned", data["empty"])
        store = open_store(self.home / "knowitall2.db")
        try:
            with store.transaction():
                for record_id, computer, agent, at in (
                        ("k-used", "laptop", "learner", "2026-12-01T10:00:00Z"),
                        ("k-newest", "laptop", "learner", "2026-12-02T10:00:00Z"),
                        ("k-saved", "laptop", "codex", "2026-12-03T10:00:00Z"),
                        ("k-desktop", "desktop", "learner", "2026-12-03T10:00:00Z")):
                    store.insert_record(
                        record_id=record_id, kind="fact", text=f"Fact {record_id}.", subjects=[], tags=[],
                        scope="global", project_id=None, verification="observed", source_kind="agent",
                        source_agent=agent, content_hash=record_id, now=at, source_session="chat-1",
                        source_computer=computer, confirmed_at="2026-12-01T09:00:00Z")
            store.log_usage(at="2026-11-30T10:00:00Z", operation="recall", agent="codex", project_id=None,
                            query="before", record_ids=["k-newest"])
            store.log_usage(at="2026-12-04T10:00:00Z", operation="briefing", agent="claude-code", project_id=None,
                            query=None, record_ids=["k-used", "k-desktop"])
        finally:
            store.close()
        data = self.browser.request("GET", path)[1]
        # Only what this computer learned; the one an agent was later given comes first.
        self.assertEqual((data["count"], data["used_examples"]), (1, True))
        example = data["example"]
        self.assertEqual(example["memory"]["id"], "k-used")
        self.assertEqual(example["chat"], {"agent": None, "project_name": None, "at": "2026-12-01T09:00:00Z",
                                           "computer": "laptop"})
        self.assertEqual(example["learned"]["at"], "2026-12-01T10:00:00Z")
        self.assertEqual([(use["operation"], use["agent"]) for use in example["uses"]], [("briefing", "claude-code")])
        self.assertEqual(self.browser.request("GET", "/dashboard/api/computers/dev-000000000000/trace")[0], 404)
        self.assertEqual(Browser(self.server.port).request("GET", path)[0], 401)


class LiveComputerTests(DashboardTests):
    """A computer's own app on the dashboard, its reads relayed to the computer and answered there."""

    def answer_reads(self, client: RemoteClient, answers: dict, stop: threading.Event) -> threading.Thread:
        def run() -> None:
            while not stop.is_set():
                for request in client.relay_wait(1):
                    path = request["path"].split("?")[0]
                    status, body = answers.get(path, (404, {"error": "not found"}))
                    client.relay_answer(request["id"], status, body)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def test_a_computers_page_is_its_own_app_answered_live(self) -> None:
        self.sign_in()
        client = self.agent("laptop")
        laptop = devices.device_id("laptop")
        status, body, _ = self.browser.request("GET", f"/dashboard/computers/{laptop}/")
        self.assertEqual(status, 200)
        self.assertIn(f'<body data-place="computer" data-computer="{laptop}">'.encode(), body)
        self.assertEqual(self.browser.request("GET", f"/dashboard/computers/{laptop}/app.js")[0], 200)
        self.assertEqual(self.browser.request("GET", f"/dashboard/computers/{laptop}")[0], 302)
        status, data, _ = self.browser.request("GET", f"/dashboard/computers/{laptop}/api/overview")
        self.assertEqual(status, 503)
        self.assertIn("laptop is not answering", data["error"])
        stop = threading.Event()
        self.addCleanup(stop.set)
        self.answer_reads(client, {"/api/overview": (200, {"version": "x", "from": "laptop"}),
                                   "/api/memories/k-x": (404, {"error": "There is no memory [k-x]."})}, stop)
        for _ in range(50):
            if self.browser.request("GET", "/dashboard/api/computers")[1]["computers"][0]["live"]:
                break
            time.sleep(0.05)
        status, data, _ = self.browser.request("GET", f"/dashboard/computers/{laptop}/api/overview?tz=0")
        self.assertEqual((status, data), (200, {"version": "x", "from": "laptop"}))
        status, data, _ = self.browser.request("GET", f"/dashboard/computers/{laptop}/api/memories/k-x")
        self.assertEqual(status, 404)
        status, data, _ = self.browser.request("POST", f"/dashboard/computers/{laptop}/api/doctor", {})
        self.assertEqual(status, 405)
        stranger = Browser(self.server.port)
        self.assertEqual(stranger.request("GET", f"/dashboard/computers/{laptop}/api/overview")[0], 401)
        self.assertEqual(self.browser.request("GET", "/dashboard/computers/dev-000000000000/api/ping")[0], 404)

    def test_a_computer_answers_only_its_own_reads(self) -> None:
        from knowitall2.server import relay

        line = relay.Relay()
        results = {}

        def ask() -> None:
            try:
                results["answer"] = line.ask("dev-a", "/api/ping", seconds=2)
            except relay.NotAnswering:
                results["answer"] = None

        with self.assertRaises(relay.NotAnswering):
            line.ask("dev-a", "/api/ping", seconds=0.1)   # never asked for reads: not answering
        self.assertEqual(line.wait("dev-a", 0), [])
        asker = threading.Thread(target=ask)
        asker.start()
        [request] = line.wait("dev-a", 2)
        self.assertFalse(line.answer("dev-b", request["id"], 200, {"ok": "wrong computer"}))
        self.assertTrue(line.answer("dev-a", request["id"], 200, {"ok": True}))
        asker.join(5)
        self.assertEqual(results["answer"], {"status": 200, "body": {"ok": True}})
        self.assertFalse(line.answer("dev-a", request["id"], 200, {}))   # late: dropped


class ComputerReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        environment.start()
        self.addCleanup(environment.stop)

    def test_a_report_is_sent_at_most_every_few_minutes(self) -> None:
        remote = mock.Mock()
        with mock.patch.object(device, "snapshot", return_value={"version": "x"}):
            self.assertTrue(device.send(remote))
            self.assertFalse(device.send(remote))
            self.assertTrue(device.send(remote, force=True))
        self.assertEqual(remote.report.call_count, 2)
        later = datetime.now(timezone.utc) + timedelta(seconds=device.EVERY_SECONDS + 1)
        self.assertTrue(device.due(now=later))

    def test_an_older_server_is_asked_again_a_little_later(self) -> None:
        remote = mock.Mock()
        remote.report.side_effect = RemoteError("not found", status=404)
        with mock.patch.object(device, "snapshot", return_value={}):
            self.assertFalse(device.send(remote))
            self.assertFalse(device.send(remote, force=True))
        self.assertEqual(remote.report.call_count, 1)
        self.assertTrue(device.due(now=datetime.now(timezone.utc) + device.UNSUPPORTED_WAIT + timedelta(minutes=1)))

    def test_a_failure_never_breaks_a_sync(self) -> None:
        remote = mock.Mock()
        remote.report.side_effect = RemoteError("cannot reach", status=None)
        with mock.patch.object(device, "snapshot", return_value={}):
            self.assertFalse(device.send(remote))
        with mock.patch.object(device, "snapshot", side_effect=RuntimeError("broken")):
            self.assertFalse(device.send(remote, force=True))
        self.assertFalse(device.send(object()))   # a client without reports, such as a test's stand-in

    def test_the_report_is_the_apps_home_numbers_kept_small(self) -> None:
        from knowitall2.app import api

        journal._last_problem.clear()
        journal.problem("learning", "learning stopped: You've hit your weekly limit")
        with mock.patch.object(api, "engine_path", return_value=None):
            report = device.snapshot()
        # Grouped hiccups, with the newest example as at/source/message for a server older than the grouping.
        [group] = report["problems"]
        self.assertEqual(("usage-limit", "normal", 1, "learning"),
                         (group["kind"], group["severity"], group["count"], group["source"]))
        self.assertEqual(group["last_at"], group["at"])
        self.assertNotIn("examples", group)
        for name in ("computer", "version", "at", "health", "learning", "stages", "recent", "agents", "daily"):
            self.assertIn(name, report)
        self.assertLessEqual(len(json.dumps(report).encode("utf-8")), device.MAX_BYTES)
        self.assertNotIn("key", json.dumps(report.get("sharing") or {}))


if __name__ == "__main__":
    unittest.main()
