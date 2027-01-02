import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _support import SystemProxy, make_repository

from knowitall2 import app as app_module
from knowitall2 import journal
from knowitall2.app import api, server
from knowitall2.memory import Memory
from knowitall2.paths import database_path
from knowitall2.store import Store

KEY = "test-key-0123456789"


class AppTestCase(unittest.TestCase):
    """A real app server on a free port, over a private data home."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.environment = mock.patch.dict(os.environ, {
            "KNOWITALL2_HOME": str(self.root / "home"), "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
            "CODEX_HOME": str(self.root / "codex"),
        })
        self.environment.start()
        api._agents.clear()
        api._engines.clear()
        api._knowledge_cache.clear()
        api._elsewhere_cache.clear()
        self.engines = mock.patch.object(api, "engine_path", return_value=None)
        self.engines.start()
        self.server = server.AppServer(KEY, relay=False)
        self.thread = threading.Thread(target=self.server.serve, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.stop()
        self.thread.join(timeout=5)
        api._waiting_count.wait()   # a background count started by a test finishes before its home goes
        self.engines.stop()
        self.environment.stop()
        self.temporary.cleanup()

    def request(self, method: str, path: str, *, body=None, headers=None, key: str | None = KEY,
                host: str | None = None) -> tuple[int, dict, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        sent = {"Host": host or f"127.0.0.1:{self.server.port}"}
        if key is not None:
            sent[server.KEY_HEADER] = key
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            sent["Content-Type"] = "application/json"
        sent.update(headers or {})
        try:
            connection.request(method, path, body=payload, headers=sent)
            response = connection.getresponse()
            data = response.read()
            received = {name.lower(): value for name, value in response.getheaders()}
        finally:
            connection.close()
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = {"_text": data.decode("utf-8", errors="replace")}
        return response.status, parsed, received

    def memory(self) -> tuple[Store, Memory]:
        store = Store.open(database_path())
        return store, Memory(store, agent="codex")


class SecurityTests(AppTestCase):
    def test_the_page_is_served_with_a_strict_policy(self) -> None:
        status, body, headers = self.request("GET", "/", key=None)
        self.assertEqual(200, status)
        self.assertIn("<title>KnowItAll2</title>", body["_text"])
        self.assertIn("default-src 'self'", headers["content-security-policy"])
        self.assertIn("frame-ancestors 'none'", headers["content-security-policy"])
        self.assertEqual("nosniff", headers["x-content-type-options"])
        status, _, headers = self.request("GET", "/app.js", key=None)
        self.assertEqual((200, "text/javascript; charset=utf-8"), (status, headers["content-type"]))

    def test_the_api_needs_the_key_and_this_host(self) -> None:
        self.assertEqual(403, self.request("GET", "/api/overview", key=None)[0])
        self.assertEqual(403, self.request("GET", "/api/overview", key="wrong")[0])
        self.assertEqual(403, self.request("GET", "/api/overview", host="evil.example.com")[0])
        self.assertEqual(403, self.request("GET", "/", key=None, host=f"attacker.test:{self.server.port}")[0])
        self.assertEqual(200, self.request("GET", "/api/ping")[0])

    def test_changes_must_be_json_from_this_origin_and_cross_origin_is_refused(self) -> None:
        self.assertEqual(403, self.request("OPTIONS", "/api/doctor")[0])
        status, _, _ = self.request("POST", "/api/doctor", body={}, headers={"Origin": "https://evil.example.com"})
        self.assertEqual(403, status)
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        try:
            connection.request("POST", "/api/doctor", body="x=1", headers={
                "Host": f"127.0.0.1:{self.server.port}", server.KEY_HEADER: KEY,
                "Content-Type": "application/x-www-form-urlencoded",
            })
            self.assertEqual(415, connection.getresponse().status)
        finally:
            connection.close()
        self.assertEqual(405, self.request("POST", "/api/overview", body={})[0])
        self.assertEqual(404, self.request("GET", "/api/nothing-here")[0])


class NoSignInTests(AppTestCase):
    def page_request(self, path: str = "/api/overview", *, headers=None, method="GET", body=None) -> int:
        sent = {server.WINDOW_HEADER: "tab-1"}
        sent.update(headers or {})
        return self.request(method, path, key=None, headers=sent, body=body)[0]

    def test_the_bookmark_works_with_no_key_and_no_sign_in(self) -> None:
        self.assertEqual(200, self.page_request())
        self.assertEqual(200, self.page_request(headers={"Sec-Fetch-Site": "same-origin"}))
        self.assertEqual(200, self.page_request(headers={"Sec-Fetch-Site": "none"}))   # the address typed in
        self.assertEqual(200, self.page_request("/api/doctor", method="POST", body={}))
        self.assertEqual(404, self.page_request("/api/sign-in", method="POST", body={}))

    def test_another_page_or_site_is_refused(self) -> None:
        self.assertEqual(403, self.page_request(headers={server.WINDOW_HEADER: ""}))
        self.assertEqual(403, self.page_request(headers={"Sec-Fetch-Site": "cross-site"}))
        self.assertEqual(403, self.page_request(headers={"Sec-Fetch-Site": "same-site"}))
        self.assertEqual(403, self.page_request("/api/doctor", method="POST", body={},
                                                headers={"Origin": "http://127.0.0.1:1"}))
        self.assertEqual(403, self.request("OPTIONS", "/api/overview", key=None)[0])
        self.assertEqual(403, self.page_request(headers={"Host": "attacker.test"}))


class RelayAnswerTests(AppTestCase):
    def test_reads_are_answered_as_the_page_gets_them_and_changes_are_refused(self) -> None:
        from knowitall2.app import relay

        status, body = relay.answer("/api/ping")
        self.assertEqual((200, True), (status, body["ok"]))
        status, body = relay.answer("/api/memories?q=nothing")
        self.assertEqual((200, 0), (status, body["total"]))
        self.assertEqual(404, relay.answer("/api/memories/k-missing")[0])
        self.assertEqual(400, relay.answer("/api/memories?kind=nonsense")[0])
        self.assertEqual(404, relay.answer("/api/doctor")[0])          # a change, even asked as a read
        self.assertEqual(404, relay.answer("/api/learning/run")[0])
        self.assertEqual(404, relay.answer("/admin/api/state")[0])


class LifetimeTests(AppTestCase):
    def test_the_server_keeps_running_when_nothing_asks(self) -> None:
        time.sleep(0.3)
        self.assertTrue(self.thread.is_alive())
        self.assertEqual(404, self.request("POST", "/api/bye", body={})[0])

    def test_only_the_launch_key_stops_the_server(self) -> None:
        status = self.request("POST", "/api/stop", body={}, key=None, headers={server.WINDOW_HEADER: "tab-1"})[0]
        self.assertEqual(401, status)   # the page itself cannot stop it
        self.assertTrue(self.thread.is_alive())
        self.assertEqual(200, self.request("POST", "/api/stop", body={})[0])
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())

    def test_a_window_that_goes_away_mid_answer_is_not_a_problem(self) -> None:
        journal._last_problem.clear()
        with mock.patch.object(server.AppHandler, "_send_json", side_effect=ConnectionAbortedError("gone")):
            with self.assertRaises(Exception):
                self.request("GET", "/api/ping")
        self.assertEqual([], journal.read_problems())

    def found(self) -> dict:
        return {"port": self.server.port, "key": KEY, "version": app_module.__version__}

    def test_an_open_app_is_found_again(self) -> None:
        self.assertIsNone(app_module.running_instance())
        app_module.instance_path().parent.mkdir(parents=True, exist_ok=True)
        app_module.instance_path().write_text(json.dumps({"port": self.server.port, "key": KEY}), encoding="utf-8")
        self.assertEqual(self.found(), app_module.running_instance())
        app_module.instance_path().write_text(json.dumps({"port": self.server.port, "key": "stale"}), encoding="utf-8")
        self.assertIsNone(app_module.running_instance())

    def test_an_open_app_is_found_with_a_system_proxy_which_never_sees_its_key(self) -> None:
        app_module.instance_path().parent.mkdir(parents=True, exist_ok=True)
        app_module.instance_path().write_text(json.dumps({"port": self.server.port, "key": KEY}), encoding="utf-8")
        with SystemProxy() as proxy:
            self.assertEqual(self.found(), app_module.running_instance())
        self.assertEqual([], proxy.seen)

    def test_opening_again_opens_a_tab_on_the_running_server(self) -> None:
        app_module.instance_path().parent.mkdir(parents=True, exist_ok=True)
        app_module.instance_path().write_text(json.dumps({"port": self.server.port, "key": KEY}), encoding="utf-8")
        with mock.patch.object(app_module, "open_window", return_value=True) as opened, \
                mock.patch.object(app_module, "_finish_shortcut"):
            self.assertEqual(0, app_module.run())
            self.assertEqual(0, app_module.run(background=True))
        opened.assert_called_once_with(f"http://127.0.0.1:{self.server.port}/")
        self.assertTrue(self.thread.is_alive())

    def test_a_newer_version_replaces_a_running_server(self) -> None:
        app_module.instance_path().parent.mkdir(parents=True, exist_ok=True)
        app_module.instance_path().write_text(json.dumps({"port": self.server.port, "key": KEY}), encoding="utf-8")
        started = []

        def start(port):
            started.append(port)
            raise OSError("not starting a real one")

        with mock.patch.object(app_module, "__version__", "99.0.0"), \
                mock.patch.object(app_module, "_start_server", side_effect=start):
            self.assertEqual(1, app_module.run(show_window=False))
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual([None], started)

    def test_an_update_restarts_a_running_server_of_another_version(self) -> None:
        from knowitall2.app import shortcut

        self.assertIsNone(app_module.ensure_running())  # nothing runs and no sign-in entry: nothing starts
        app_module.instance_path().parent.mkdir(parents=True, exist_ok=True)
        app_module.instance_path().write_text(json.dumps({"port": self.server.port, "key": KEY}), encoding="utf-8")
        with mock.patch.object(app_module.subprocess, "Popen") as popen:
            self.assertIsNone(app_module.ensure_running())  # the same version keeps running
            shortcut.launcher_path().write_text("launcher", encoding="utf-8")
            with mock.patch.object(app_module, "__version__", "99.0.0"), \
                    mock.patch.dict(os.environ, {"KNOWITALL2_UPDATING": "1"}):
                self.assertIn("restarted", app_module.ensure_running())
                self.assertEqual(os.environ["KNOWITALL2_UPDATING"], "1")
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())
        command = popen.call_args.args[0]
        self.assertEqual(command[1:], [str(shortcut.launcher_path()), "--background"])
        environment = popen.call_args.kwargs["env"]
        self.assertNotIn("KNOWITALL2_UPDATING", environment)
        self.assertEqual(environment["KNOWITALL2_HOME"], os.environ["KNOWITALL2_HOME"])

    def test_setup_starts_the_app_in_the_background_when_none_runs(self) -> None:
        from knowitall2.app import shortcut

        shortcut.launcher_path().parent.mkdir(parents=True, exist_ok=True)
        shortcut.launcher_path().write_text("launcher", encoding="utf-8")
        shortcut.save_state({"start_menu": "created", "startup": "created"})
        with mock.patch.object(app_module.subprocess, "Popen") as popen:
            self.assertIn("started the app in the background", app_module.ensure_running())
            shortcut.save_state({"start_menu": "created", "startup": "removed"})
            self.assertIsNone(app_module.ensure_running())   # the user removed the sign-in entry
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0][1:], [str(shortcut.launcher_path()), "--background"])

    def test_the_usual_port_is_used_unless_another_program_holds_it(self) -> None:
        made = []

        class Fake:
            def __init__(self, key, *, port):
                if port == app_module.DEFAULT_PORT:
                    raise OSError("in use")
                made.append(port)

        with mock.patch.object(app_module, "AppServer", Fake):
            app_module._start_server(None)
            app_module._start_server(5555)
        self.assertEqual([0, 5555], made)
        self.assertIn(str(app_module.DEFAULT_PORT), journal.read_problems()[0]["message"])


class ScreenTests(AppTestCase):
    def test_overview_distinguishes_pending_skipped_and_incomplete_setup(self) -> None:
        from knowitall2.agents import adapter_for, server_launch
        from knowitall2.agents.base import remove_skill
        from knowitall2.agents.setup_state import set_skipped

        codex = adapter_for("codex")
        codex.home.mkdir()
        codex.setup(server_launch())
        claude = adapter_for("claude-code")
        claude.config_dir.mkdir()
        claude.config_path.write_text("{}", encoding="utf-8")

        for expected in ("pending", "skipped", "configured"):
            if expected == "skipped":
                set_skipped("claude-code", True)
            elif expected == "configured":
                set_skipped("claude-code", False)
                claude.setup(server_launch())
                remove_skill(claude.skills_dir)
            api._agents.clear()
            status, data, _ = self.request("GET", "/api/overview")
            self.assertEqual(200, status)
            agents = {agent["key"]: agent for agent in data["agents"]}
            self.assertEqual("configured", agents["codex"]["setup"])
            self.assertEqual(expected, agents["claude-code"]["setup"])
            items = [item for item in data["health"]["items"] if "Claude Code" in item["text"]]
            if expected == "skipped":
                self.assertEqual([], items)
            else:
                self.assertEqual(["attention" if expected == "pending" else "problem"],
                                 [item["level"] for item in items])
                self.assertIn("setup claude-code", items[0]["action"]["hint"])

    def test_the_overview_reports_health_use_and_learning(self) -> None:
        store, memory = self.memory()
        try:
            project = make_repository(self.root / "alpha", "https://gitlab.example.com/team/alpha.git")
            memory.remember("Always tag releases.", kind="rule", source="user")
            memory.remember("The NAS is nas01.", subjects=["NAS"])
            memory.briefing(project_path=project)
            memory.recall("nas", project_path=project)
            memory.recall("printer", project_path=project)
            journal.record(store, "candidate", "A learned fact.", outcome="saved", run="r-1")
            journal.record(store, "candidate", "An invented fact.", outcome="rejected", run="r-1",
                           details={"reason": "evidence not in the session"})
        finally:
            store.close()
        status, data, _ = self.request("GET", "/api/overview?tz=0")
        self.assertEqual(200, status)
        today = data["periods"]["today"]
        self.assertEqual((1, 2, 1, 1, 1, 2), (today["briefings"], today["recalls"], today["recall_hits"],
                                              today["learned"], today["rejected"], today["saved"]))
        self.assertEqual(2, data["memories"]["active"])
        self.assertEqual("attention", data["health"]["level"])
        self.assertIn("Learning is off", " ".join(item["text"] for item in data["health"]["items"]))
        self.assertEqual(14, len(data["daily"]))
        self.assertEqual(1, data["daily"][-1]["user"])
        self.assertFalse(data["learning"]["enabled"])

    def test_activity_pages_back_and_filters(self) -> None:
        store, memory = self.memory()
        try:
            for number in range(5):
                memory.remember(f"Host number {number} is server{number}.")
            journal.record(store, "candidate", "From one run.", outcome="saved", run="r-9")
            # A measurement of the run is not activity: it never takes a candidate's place in the run's list.
            journal.record(store, "repeat_check", "Checked a repeat", outcome="saved", run="r-9")
        finally:
            store.close()
        status, first, _ = self.request("GET", "/api/activity?limit=3")
        self.assertEqual((200, 3), (status, len(first["events"])))
        self.assertIsNotNone(first["next"])
        _, older, _ = self.request("GET", f"/api/activity?limit=3&before={first['next']}")
        self.assertEqual(2, len(older["events"]))
        self.assertNotIn("candidate", [event["kind"] for event in first["events"] + older["events"]])
        _, run, _ = self.request("GET", "/api/activity?run=r-9")
        self.assertEqual(["From one run."], [event["summary"] for event in run["events"]])
        self.assertEqual(400, self.request("GET", "/api/activity?group=everything")[0])

    def test_problems_are_listed_and_a_failure_is_recorded_as_one(self) -> None:
        journal._last_problem.clear()
        journal.problem("learning", "learning stopped: Not logged in")
        _, data, _ = self.request("GET", "/api/problems")
        self.assertEqual(["learning stopped: Not logged in"], [item["message"] for item in data["problems"]])
        self.assertEqual([("learning", 1)], [(group["kind"], group["count"]) for group in data["groups"]])
        # Recorded problems are troubleshooting notes, never a Needs-you alarm on Home.
        _, overview, _ = self.request("GET", "/api/overview")
        self.assertNotIn("problem", " ".join(item["text"] for item in overview["health"]["items"]).lower())
        self.assertEqual(["learning"], [group["kind"] for group in overview["problems"]])
        status, cleared, _ = self.request("POST", "/api/problems/clear", body={})
        self.assertEqual(200, status)
        _, after, _ = self.request("GET", "/api/problems")
        self.assertEqual(([], 1, cleared["cleared_at"]), (after["groups"], after["hidden"], after["cleared_at"]))
        _, everything, _ = self.request("GET", "/api/problems?all=1")
        self.assertEqual(1, everything["total"])
        with mock.patch("knowitall2.app.api.Store.open", side_effect=RuntimeError("disk gone")):
            status, body, _ = self.request("GET", "/api/overview")
        self.assertEqual(500, status)
        self.assertIn("disk gone", body["error"])
        self.assertIn("GET /api/overview failed", journal.read_problems()[0]["message"])


class HomeTests(AppTestCase):
    def test_home_counts_the_four_stages_from_what_happened_today(self) -> None:
        store, memory = self.memory()
        try:
            project = make_repository(self.root / "alpha", "https://gitlab.example.com/team/alpha.git")
            saved = memory.remember("The NAS is nas01.", subjects=["NAS"], detect_project=False).record
            memory.remember("Releases are cut from main.", kind="decision", project_path=project)
            memory.briefing(project_path=project)
            memory.recall("nas", project_path=project)
            memory.recall("printer", project_path=project)
            journal.record(store, "learning", "Learned from 1 session", outcome="ok", run="r-1", details={
                "sessions": [{"session": "s-1"}, {"session": "s-2"}, {"session": "s-1"}], "calls": 1})
            journal.record(store, "candidate", "A learned fact.", outcome="saved", run="r-1", record_ids=[saved.id])
        finally:
            store.close()
        status, data, _ = self.request("GET", "/api/overview?tz=0")
        self.assertEqual(200, status, data)
        stages = data["stages"]
        self.assertEqual(["alpha"], stages["agents"]["projects"])
        self.assertEqual(["alpha"], stages["agents"]["working_now"])
        self.assertEqual((2, 1), (stages["learns"]["chats"], stages["learns"]["kept"]))
        self.assertEqual(2, stages["remembers"]["added"])
        self.assertEqual({"briefings": 1, "briefing_hits": 1, "searches": 2, "search_hits": 1}, stages["helps"])
        self.assertIsNone(stages["waiting"])   # Home never starts the slow count itself
        self.assertNotIn("address", json.dumps(data["health"]))
        self.assertGreaterEqual(data["latest"], data["recent"][0]["seq"])   # the feed asks for what comes after it

    def test_the_feed_gives_only_what_is_new(self) -> None:
        store, memory = self.memory()
        try:
            memory.remember("The NAS is nas01.")
            latest = store.latest_event()
            memory.remember("The printer is prn02.")
        finally:
            store.close()
        status, data, _ = self.request("GET", f"/api/feed?after={latest}")
        self.assertEqual(200, status, data)
        self.assertEqual(["remember"], [event["kind"] for event in data["events"]])
        self.assertEqual(latest + 1, data["latest"])
        self.assertEqual([], self.request("GET", f"/api/feed?after={data['latest']}")[1]["events"])
        self.assertEqual(400, self.request("GET", "/api/feed?after=soon")[0])

    def test_a_burst_larger_than_one_answer_comes_whole_over_several(self) -> None:
        store, memory = self.memory()
        try:
            start = store.latest_event()
            for number in range(api.FEED_LIMIT + 1):
                journal.record(store, "remember", f"Saved number {number}.", outcome="saved")
        finally:
            store.close()
        _, first, _ = self.request("GET", f"/api/feed?after={start}")
        _, second, _ = self.request("GET", f"/api/feed?after={first['latest']}")
        self.assertEqual((True, False), (first["more"], second["more"]))
        summaries = [event["summary"] for event in reversed(first["events"] + second["events"])]
        # Newest first in each answer; together, every entry once (the second answer holds the newest).
        self.assertEqual(sorted(f"Saved number {number}." for number in range(api.FEED_LIMIT + 1)), sorted(summaries))
        self.assertEqual(api.FEED_LIMIT + 1, len(set(summaries)))

    def test_tidy_up_falling_behind_never_shows_on_home(self) -> None:
        # It is a status of tidy-up's allowance, on the Learning page only: it catches up by itself.
        learning = {"enabled": True, "engine_found": True, "engine": "Claude Code", "last_run": None}
        behind = {"ready": 17, "calls_left": 0, "behind_since": "2026-12-05T00:33:12+00:00", "growing_at_cap": True}
        for status in (behind, {**behind, "blocked_since": "2026-12-06T00:00:00+00:00"}):
            with self.subTest(status=status):
                items = api._health({**learning, "maintenance": {"calls_per_day": 8, "status": status}}, [], 0)["items"]
                self.assertFalse(any("tidy-up" in item["text"].lower() for item in items))

    def test_needs_you_keeps_reasons_and_addresses_in_the_details(self) -> None:
        learning = {"enabled": True, "engine_found": True, "engine": "Claude Code",
                    "last_run": {"outcome": "stopped", "summary": "Learning stopped: Not logged in as someone@example.com"}}
        health = api._health(learning, [], 0)
        sharing = {"problem_status": 500, "agents": ["codex"], "problem": "HTTP 500 from https://memory.example.com",
                   "problem_kind": "server", "address": "https://memory.example.com", "stuck": False}
        api._add_sharing_health(health, sharing)
        shown = " ".join(item["text"] for item in health["items"])
        hidden = " ".join(item["detail"] for item in health["items"])
        self.assertNotIn("example.com", shown)
        self.assertIn("someone@example.com", hidden)
        self.assertIn("https://memory.example.com", hidden)

    def test_one_memory_is_followed_from_its_chat_to_an_agent_given_it(self) -> None:
        self.assertEqual((None, 0), tuple(self.request("GET", "/api/trace")[1][key] for key in ("example", "count")))
        store, memory = self.memory()
        try:
            project = make_repository(self.root / "alpha", "https://gitlab.example.com/team/alpha.git")
            older = memory.remember("The printer is prn02.", project_path=project).record
            used = memory.remember("The NAS is nas01.", subjects=["NAS"], project_path=project).record
            for record in (older, used):
                journal.record(store, "candidate", record.text, outcome="saved", run="r-1", agent="codex",
                               record_ids=[record.id], details={"kind": "fact"})
            memory.recall("nas", project_path=project)
        finally:
            store.close()
        status, data, _ = self.request("GET", "/api/trace")
        self.assertEqual(200, status, data)
        example = data["example"]
        # The memory an agent was given since is the example; the one never given is not, while one was.
        self.assertTrue(data["used_examples"])
        self.assertEqual((1, used.id, "active"), (data["count"], example["memory"]["id"], example["memory"]["status"]))
        self.assertEqual(("codex", "fact"), (example["chat"]["agent"], example["learned"]["kind"]))
        self.assertEqual([("recall", "nas", 1)], [(use["operation"], use["query"], use["position"])
                                                 for use in example["uses"]])

    def test_following_a_memory_stops_at_a_replacement_loop(self) -> None:
        store, memory = self.memory()
        try:
            first = memory.remember("The NAS is nas01.", detect_project=False).record
            second = memory.remember("The printer is prn02.", detect_project=False).record
            # Two memories synced out of order that name each other as their replacement.
            store.connection.execute("UPDATE records SET status = 'superseded', superseded_by = ? WHERE id = ?",
                                     (second.id, first.id))
            store.connection.execute("UPDATE records SET status = 'superseded', superseded_by = ? WHERE id = ?",
                                     (first.id, second.id))
            store.connection.commit()
            journal.record(store, "candidate", first.text, outcome="saved", record_ids=[first.id])
        finally:
            store.close()
        status, data, _ = self.request("GET", "/api/trace")
        self.assertEqual((200, "superseded"), (status, data["example"]["memory"]["status"]))


class SlowCountTests(AppTestCase):
    def test_the_waiting_count_runs_in_the_background_and_is_kept_with_its_age(self) -> None:
        started, release = threading.Event(), threading.Event()

        def count() -> dict:
            started.set()
            release.wait(5)
            return {"logs": 3, "active": 1, "ready": 2, "characters": 10}

        job = api._Background("test-waiting", 60, count)
        first = job.get()
        self.assertTrue(started.wait(5))
        self.assertEqual((None, True), (first["as_of"], first["refreshing"]))   # the page did not wait
        self.assertEqual((None, True), (job.get()["as_of"], job.get()["refreshing"]))   # still one count
        release.set()
        job.wait()
        done = job.get()
        self.assertEqual((2, False), (done["ready"], done["refreshing"]))
        self.assertIsNotNone(done["as_of"])
        # A new window (a fresh job) shows the saved count at once, with its age.
        again = api._Background("test-waiting", 60, count)
        self.assertEqual(2, again.peek()["ready"])
        self.assertEqual(done["as_of"], again.peek()["as_of"])

    def test_a_failed_count_keeps_the_last_good_one(self) -> None:
        answers = [{"ready": 4}]

        def count() -> dict:
            if not answers:
                raise RuntimeError("the chats folder is gone")
            return answers.pop()

        job = api._Background("test-failing", 60, count)
        job.get()
        job.wait()
        job.stale()
        job.get()
        job.wait()
        shown = job.get()
        self.assertEqual((4, "the chats folder is gone"), (shown["ready"], shown["error"]))
        self.assertIsNotNone(shown["failed_at"])
        self.assertFalse(shown["refreshing"])   # it waits before trying again

    def test_the_real_count_runs_in_a_process_of_its_own(self) -> None:
        # This home has no chats: the separate process answers with an empty count.
        found = api._count_waiting()
        self.assertEqual((0, 0, 0), (found["logs"], found["active"], found["ready"]))
        self.assertEqual({"week": None, "before": None}, found["share"])   # no chats to compare with
        with mock.patch("knowitall2.learning.learner.learn") as learn:   # never in the app's own process
            api._count_waiting()
        learn.assert_not_called()

    def test_the_count_reads_the_same_folders_as_the_app_when_they_are_relative(self) -> None:
        chat = self.root / "claude" / "projects" / "work" / "1d2c3b4a-0000-0000-0000-000000000000.jsonl"
        chat.parent.mkdir(parents=True)
        chat.write_text('{"type": "user", "message": {"content": "hello"}}\n', encoding="utf-8")
        here = os.getcwd()
        os.chdir(self.root)
        try:
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "claude"}):
                found = api._count_waiting()
        finally:
            os.chdir(here)
        self.assertEqual(1, found["logs"])

    def test_closing_the_app_stops_a_count_and_removes_its_folder(self) -> None:
        import subprocess
        import sys

        folder = self.root / "count-folder"
        folder.mkdir()
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        with api._workers_lock:
            api._workers[process] = str(folder)
        api.stop_workers()
        self.assertIsNotNone(process.poll())
        self.assertFalse(folder.exists())
        self.assertEqual({}, api._workers)

    def test_a_count_that_fails_in_its_process_says_why(self) -> None:
        def fails(argv, **options) -> object:
            out = Path(argv[argv.index("--out") + 1])
            out.write_text(json.dumps({"error": "the chats folder is gone"}), encoding="utf-8")
            return mock.Mock(returncode=0, communicate=mock.Mock(return_value=(None, b"")))

        with mock.patch("subprocess.Popen", side_effect=fails):
            with self.assertRaisesRegex(RuntimeError, "the chats folder is gone"):
                api._count_waiting()
        crashed = mock.Mock(returncode=1, communicate=mock.Mock(return_value=(None, b"Traceback\nImportError: x")))
        with mock.patch("subprocess.Popen", return_value=crashed):
            with self.assertRaisesRegex(RuntimeError, "ImportError: x"):
                api._count_waiting()
        self.assertEqual({}, api._workers)

    def test_a_count_made_before_the_last_learning_run_is_old(self) -> None:
        counts = []

        def count() -> dict:
            counts.append(1)
            return {"ready": len(counts)}

        job = api._Background("test-changed", 3600, count)
        job.get()
        job.wait()
        made = job.get()["as_of"]
        self.assertEqual(1, len(counts))
        job.get(changed_at="2999-01-01T00:00:00Z")
        job.wait()
        self.assertEqual(2, len(counts))
        self.assertGreaterEqual(job.get()["as_of"], made)


class MemoryScreenTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project = make_repository(self.root / "alpha", "https://gitlab.example.com/team/alpha.git")
        store, memory = self.memory()
        try:
            self.nas = memory.remember("The NAS is nas01.", subjects=["NAS"]).record
            self.rule = memory.remember("Always tag releases.", kind="rule", source="user").record
            self.decision = memory.remember("Releases are cut from main.", kind="decision",
                                            project_path=self.project).record
        finally:
            store.close()

    def ids(self, path: str) -> list[str]:
        status, data, _ = self.request("GET", path)
        self.assertEqual(200, status, data)
        return [item["id"] for item in data["items"]]

    def test_odd_page_numbers_are_a_plain_refusal_or_an_empty_page(self) -> None:
        self.assertEqual([], self.ids("/api/memories?offset=1000000"))
        self.assertEqual(3, len(self.ids("/api/memories?offset=-5")))
        for path in ("/api/memories?offset=" + "1" + "0" * 30, "/api/memories?offset=1e9", "/api/activity?before="
                     + "9" * 25, "/api/activity?limit=" + "9" * 25):
            with self.subTest(path=path):
                status, data, _ = self.request("GET", path)
                self.assertEqual(400, status, data)
                self.assertRegex(data["error"], "must be a whole number|is too large")

    def test_memories_are_searched_and_filtered_without_counting_as_use(self) -> None:
        self.assertEqual(3, len(self.ids("/api/memories")))
        self.assertEqual([self.nas.id], self.ids("/api/memories?q=nas"))
        self.assertEqual([self.rule.id], self.ids("/api/memories?kind=rule"))
        self.assertEqual([self.rule.id], self.ids("/api/memories?origin=user"))
        self.assertEqual({self.nas.id, self.rule.id}, set(self.ids("/api/memories?project=global")))
        self.assertEqual([self.decision.id], self.ids(f"/api/memories?project={self.decision.project_id}"))
        self.assertEqual(3, len(self.ids("/api/memories?sort=unused")))
        self.assertEqual([], self.ids("/api/memories?status=inactive"))
        self.assertEqual(400, self.request("GET", "/api/memories?kind=gossip")[0])
        _, known, _ = self.request("GET", "/api/projects")
        self.assertEqual((["alpha"], 2), ([item["name"] for item in known["projects"] if item["memories"]], known["global"]))
        store = Store.open(database_path())
        try:
            self.assertEqual(0, store.usage_counts(since="2000-01-01T00:00:00Z").get("recall", {"count": 0})["count"])
        finally:
            store.close()

    def test_a_memory_shows_its_use_and_what_replaced_it(self) -> None:
        store, memory = self.memory()
        try:
            memory.recall("nas", project_path=self.project)
        finally:
            store.close()
        _, detail, _ = self.request("GET", f"/api/memories/{self.nas.id}")
        self.assertEqual((1, {"recall": 1}), (detail["memory"]["recall_count"], detail["memory"]["uses"]))
        status, result, _ = self.request("POST", f"/api/memories/{self.nas.id}/correct", body={"text": "The NAS is nas02."})
        self.assertEqual(200, status, result)
        _, newer, _ = self.request("GET", f"/api/memories/{result['id']}")
        self.assertEqual(("user_stated", [self.nas.id]), (newer["memory"]["verification"],
                                                          [item["id"] for item in newer["memory"]["replaced"]]))
        self.assertEqual(("remember", "updated", "app"), (newer["events"][0]["kind"], newer["events"][0]["outcome"],
                                                          newer["events"][0]["agent"]))
        _, older, _ = self.request("GET", f"/api/memories/{self.nas.id}")
        self.assertEqual(("superseded", result["id"]), (older["memory"]["status"], older["replaced_by"]["id"]))
        self.assertEqual([self.nas.id], self.ids("/api/memories?status=inactive&q=nas01"))

    def test_actions_follow_the_same_rules_as_everywhere_else(self) -> None:
        path = f"/api/memories/{self.nas.id}"
        self.assertEqual(200, self.request("POST", path + "/confirm", body={})[0])
        self.assertEqual("user_stated", self.request("GET", path)[1]["memory"]["verification"])
        status, body, _ = self.request("POST", path + "/correct", body={"text": "The NAS password is hunter22 now."})
        self.assertEqual(400, status)
        self.assertIn("secret", body["error"])
        self.assertEqual(400, self.request("POST", path + "/correct", body={"text": "The NAS is nas01."})[0])
        self.assertEqual(200, self.request("POST", path + "/forget", body={"reason": "moved"})[0])
        self.assertEqual(("retired", "moved"), tuple(self.request("GET", path)[1]["memory"][key]
                                                     for key in ("status", "retired_reason")))
        self.assertEqual(400, self.request("POST", path + "/correct", body={"text": "The NAS is nas03."})[0])
        self.assertEqual(200, self.request("POST", path + "/restore", body={})[0])
        self.assertEqual("active", self.request("GET", path)[1]["memory"]["status"])
        self.assertEqual(404, self.request("GET", "/api/memories/k-0000000000")[0])
        self.assertEqual(404, self.request("POST", "/api/memories/k-0000000000/forget", body={})[0])


    def test_a_change_in_the_app_rewrites_the_knowledge_files(self) -> None:
        with mock.patch("knowitall2.known.nudge") as refresh:
            self.assertEqual(200, self.request("POST", f"/api/memories/{self.nas.id}/confirm", body={})[0])
            deadline = time.monotonic() + 5  # checked after the answer is sent
            while not refresh.called and time.monotonic() < deadline:
                time.sleep(0.01)
        refresh.assert_called_once_with()


class LearningScreenTests(AppTestCase):
    def test_helper_switch_preserves_preferences_and_rejects_stale_saves(self):
        path = "/api/learning/helpers"
        original = self.request("GET", "/api/learning")[1]["api_learning"]["preferences"]
        body = {"action": "configure", "values": {"enabled": True, "limit_usd": 3, "filing_model": ""},
                "expected": original}
        code, result, _ = self.request("POST", path, body=body)
        self.assertEqual(200, code)
        self.assertFalse(result["active"])  # still needs learning consent
        self.assertEqual(400, self.request("POST", path, body=body)[0])
        self.assertEqual(400, self.request("POST", "/api/learning/settings",
                                           body={"api_limit_usd": 9})[0])
        with mock.patch.dict(os.environ, {"KNOWITALL2_OPENAI_API_KEY": "synthetic"}), \
                mock.patch("knowitall2.learning.api_engine._post", return_value={"input_tokens": 3}) as post:
            os.environ.pop("KNOWITALL2_OPENAI_API_KEY_FILE", None)
            self.assertEqual(200, self.request("POST", path, body={"action": "test"})[0])
            self.assertEqual("/input_tokens", post.call_args.args[0])
        self.assertEqual(200, self.request("POST", path, body={
            "action": "configure", "values": {"enabled": False}})[0])
        data = self.request("GET", "/api/learning")[1]
        self.assertEqual("", data["settings"]["api_quick_model"])
        self.assertEqual("gpt-5.6-luna", data["api_learning"]["preferences"]["quick_model"])


    def test_api_routes_are_optional_independent_and_validated(self):
        path = "/api/learning/settings"
        view = self.request("GET", "/api/learning")[1]
        self.assertFalse(view["api_learning"]["active"])
        self.assertEqual("", view["settings"]["api_quick_model"])
        self.assertEqual("", view["settings"]["api_filing_model"])
        for bad in ({"api_quick_model": "gpt-6-luna"}, {"api_limit_usd": True}, {"api_limit_usd": 101},
                    {"api_limit_usd": 1.5}, {"api_filing_model": []}, {"api_fallback": "false"},
                    {"api_quick_model": "anything", "api_limit_usd": 5}):
            with self.subTest(body=bad):
                self.assertEqual(400, self.request("POST", path, body=bad)[0])
        choices = {"api_quick_model": "gpt-6-luna", "api_filing_model": "gpt-5.6-luna",
                   "api_limit_usd": 3, "api_fallback": True}
        with mock.patch.dict(os.environ, {"KNOWITALL2_OPENAI_API_KEY": "hidden-placeholder"}):
            self.assertEqual(200, self.request("POST", path, body=choices)[0])
            view = self.request("GET", "/api/learning")[1]
            self.assertTrue(view["api_learning"]["key_available"])
            self.assertNotIn("hidden-placeholder", str(view))
            self.assertEqual(choices, {key: view["settings"][key] for key in choices})
        self.assertEqual(200, self.request("POST", path, body={"api_quick_model": ""})[0])
        saved = self.request("GET", "/api/learning")[1]["settings"]
        self.assertEqual(("", "gpt-5.6-luna"), (saved["api_quick_model"], saved["api_filing_model"]))

    def test_learning_keeps_failed_final_review_visible_after_quick_success(self) -> None:
        from knowitall2.learning.state import LearnerState
        from knowitall2.learning.provenance import hold
        state = LearnerState()
        state.logs[str(self.root / "chat.jsonl")] = {
            "status": "done", "offset": 100, "settled": 0, "final_failures": 2,
            "pending_reviews": {"final": {"reason": "source review incomplete"}}}
        state.save()
        store, memory = self.memory()
        try:
            record = memory.remember("The lab router uses local DNS.", tags=["provisional"]).record
            store.set_tags(record.id, ["provisional"], now=memory.now())
            hold(store, record, "source review needed")
        finally:
            store.close()
        with mock.patch.object(api, "_waiting", return_value={}):
            status, data, _ = self.request("GET", "/api/learning")
        self.assertEqual(200, status)
        self.assertEqual((1, 2, 1), tuple(data["review_progress"][key]
                                         for key in ("final_pending", "final_failures", "source_pending")))

    def test_learning_shows_runs_and_why_candidates_were_not_kept(self) -> None:
        store = Store.open(database_path())
        try:
            journal.record(store, "learning", "Learned from 1 session", outcome="ok", run="r-1", details={
                "sessions": [{"session": "s-1", "dossiers": 1, "characters": 10}], "calls": 2,
                "usage": {"input_tokens": 1000, "output_tokens": 100},
                "maintenance": {"calls": 1, "usage": {"input_tokens": 500}},
            })
            journal.record(store, "candidate", "Kept.", outcome="saved", run="r-1")
            for text in ("Invented.", "Also invented."):
                journal.record(store, "candidate", text, outcome="rejected", run="r-1",
                               details={"reason": "evidence not in the session"})
        finally:
            store.close()
        with mock.patch.object(api, "_waiting", return_value={"logs": 3, "active": 1, "ready": 2, "characters": 10}):
            status, data, _ = self.request("GET", "/api/learning")
        self.assertEqual(200, status, data)
        week = data["week"]
        self.assertEqual((1, 1, 2, 1, 1500, 100), (week["runs"], week["sessions"], week["calls"], week["review_calls"],
                                                   week["tokens"]["input_tokens"], week["tokens"]["output_tokens"]))
        self.assertEqual(({"saved": 1, "rejected": 2}, {"evidence not in the session": 2}),
                         (week["candidates"], week["reasons"]))
        self.assertEqual(("r-1", 2, False), (data["runs"][0]["run_id"], data["waiting"]["ready"],
                                             data["settings"]["enabled"]))

    def test_settings_are_checked_and_turning_learning_on_is_recorded(self) -> None:
        with mock.patch("knowitall2.learning.command.find_claude_cli", return_value=Path("claude.exe")), \
                mock.patch("knowitall2.learning.command.find_codex_cli", return_value=None):
            status, data, _ = self.request("POST", "/api/learning/settings", body={"enabled": True, "max_calls_per_day": 30})
        self.assertEqual(200, status, data)
        self.assertEqual((True, "claude-cli", "sonnet", 30), tuple(data["settings"][key] for key in (
            "enabled", "backend", "model", "max_calls_per_day")))
        for bad in ({"max_calls_per_run": 0}, {"backend": "other-engine"}, {"model": "bad model!"}, {"enabled": "yes"},
                    {"settle_minutes": True}):
            with self.subTest(body=bad):
                self.assertEqual(400, self.request("POST", "/api/learning/settings", body=bad)[0])
        self.assertEqual(200, self.request("POST", "/api/learning/settings", body={"enabled": False})[0])
        store = Store.open(database_path())
        try:
            recorded = [(event["summary"], event["agent"]) for event in reversed(store.events(kinds=["settings"]))]
        finally:
            store.close()
        self.assertEqual([("Learning turned on: engine claude-cli, model sonnet", "app"),
                          ("Learning limits changed: max calls per day 30", "app"),
                          ("Learning turned off", "app")], recorded)

    def test_the_learning_page_shows_tidy_ups_allowance_and_state_and_can_raise_it(self) -> None:
        from knowitall2.learning import health
        from knowitall2.learning.state import LearnerSettings, save_settings

        self.assertIsNone(self.request("GET", "/api/learning")[1]["maintenance"])   # learning is off
        save_settings(LearnerSettings(enabled=True))
        health.observe_maintenance(now=datetime.now(timezone.utc), ready=17, budget_left=0, pressure=True,
                                   blocked=False, worked=True, growing_at_cap=True)
        upkeep = self.request("GET", "/api/learning")[1]["maintenance"]
        self.assertEqual((8, 17, True), (upkeep["calls_per_day"], upkeep["status"]["ready"],
                                         upkeep["status"]["growing_at_cap"]))
        self.assertNotIn("maintenance", self.request("GET", "/api/overview")[1]["learning"])
        for bad in (-1, 101, True, "12"):
            with self.subTest(value=bad):
                body = {"maintenance_calls_per_day": bad}
                self.assertEqual(400, self.request("POST", "/api/learning/settings", body=body)[0])
        status, data, _ = self.request("POST", "/api/learning/settings", body={"maintenance_calls_per_day": 20})
        self.assertEqual((200, 20), (status, data["settings"]["maintenance_calls_per_day"]))
        store = Store.open(database_path())
        try:
            self.assertEqual("Learning limits changed: maintenance calls per day 20",
                             store.events(kinds=["settings"])[0]["summary"])
        finally:
            store.close()

    def test_run_now_starts_one_background_run(self) -> None:
        from knowitall2.learning.state import LearnerSettings, save_settings

        self.assertEqual(400, self.request("POST", "/api/learning/run", body={})[0])
        save_settings(LearnerSettings(enabled=True))
        with mock.patch("knowitall2.hooks.maybe_start_learner", return_value=True) as start:
            status, data, _ = self.request("POST", "/api/learning/run", body={})
        self.assertEqual((200, True), (status, data["started"]))
        start.assert_called_once_with(force=True)
        with mock.patch.object(api.RunLock, "busy", return_value=True):
            self.assertFalse(self.request("POST", "/api/learning/run", body={})[1]["started"])

    def test_an_update_while_the_window_is_open_asks_to_reopen_instead_of_judging_agents(self) -> None:
        from knowitall2 import __version__

        broken = [{"name": "Codex", "key": "codex", "installed": True, "ok": False,
                   "checks": [{"name": "Codex Skill", "ok": False, "detail": "outdated", "fix": None}]}]
        with mock.patch.object(api, "agent_status", return_value=broken), \
                mock.patch.object(api, "_SEEN_AT_START", "0.0.1"), mock.patch.object(api, "_seen_version", return_value="0.0.1"):
            texts = [item["text"] for item in self.request("GET", "/api/overview")[1]["health"]["items"]]
        self.assertIn("Codex is not fully connected to KnowItAll2.", texts)   # not updated: the checks stand
        with mock.patch.object(api, "agent_status", return_value=broken), \
                mock.patch.object(api, "_SEEN_AT_START", "0.0.1"), mock.patch.object(api, "_seen_version", return_value="9.9.9"):
            data = self.request("GET", "/api/overview")[1]
        texts = [item["text"] for item in data["health"]["items"]]
        self.assertEqual("9.9.9", data["updated_to"])
        self.assertTrue(any(text.startswith("KnowItAll2 was updated to 9.9.9") for text in texts), texts)
        self.assertNotIn("Codex is not fully connected to KnowItAll2.", texts)
        self.assertEqual((None, []), (data["agents"][0]["ok"], data["agents"][0]["checks"]))
        # A window started from a newer source than the one set up (a developer's run) is no update.
        with mock.patch.object(api, "_SEEN_AT_START", "0.0.1"), mock.patch.object(api, "_seen_version", return_value=__version__):
            self.assertIsNone(api._updated_since_start())

    def test_learning_shows_both_engines_and_which_chats_each_learns(self) -> None:
        from knowitall2.app import api
        from knowitall2.learning import availability, ledger
        from knowitall2.learning.state import LearnerSettings, save_settings

        save_settings(LearnerSettings(enabled=True, backend="claude-cli", route_by_source=True))
        now = datetime.now(timezone.utc).isoformat()
        rows = [{"event": "start", "id": "a-1", "at": now, "actual_engine": "codex-cli", "session": "c1", "source": "codex"},
                {"event": "start", "id": "a-2", "at": now, "actual_engine": "claude-cli"}]
        ledger.path().parent.mkdir(parents=True, exist_ok=True)
        ledger.path().write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        api._engine_use.clear()
        with mock.patch.object(availability, "active", side_effect=lambda name: {"retry_at": now} if name == "codex-cli" else None):
            status, data, _ = self.request("GET", "/api/learning?tz=0")
            home = self.request("GET", "/api/overview?tz=0")[1]["learning"]["engines"]
        self.assertEqual(200, status)
        claude, codex = data["routing"]
        self.assertEqual(("claude-cli", True, "own", None), (claude["key"], claude["primary"], claude["learns"], claude["paused_until"]))
        self.assertEqual(1, claude["today"]["upkeep"])
        self.assertEqual(("codex-cli", False, "own", now, "medium"),
                         (codex["key"], codex["primary"], codex["learns"], codex["paused_until"], codex["effort"]))
        self.assertEqual({"calls": 1, "upkeep": 0, "chats": 1, "took_over": 0}, codex["week"])
        self.assertEqual(data["routing"], home)

        save_settings(LearnerSettings(enabled=True, backend="claude-cli", route_by_source=False))
        claude, codex = self.request("GET", "/api/learning")[1]["routing"]
        self.assertEqual(("all", "none"), (claude["learns"], codex["learns"]))

    def test_the_user_lets_the_other_engine_learn_a_paused_engines_waiting_chats(self) -> None:
        from knowitall2.learning import availability
        from knowitall2.learning.extractor import ExtractionError
        from knowitall2.learning.state import LearnerSettings, save_settings

        save_settings(LearnerSettings(enabled=True, backend="claude-cli"))
        availability.note("claude-cli", ExtractionError("You've hit your limit", blocking=True, category="quota"))
        with mock.patch("knowitall2.hooks.maybe_start_learner", return_value=True) as start, \
                mock.patch("knowitall2.learning.cover.installed", return_value=True):
            body = {"engine": "claude-cli", "answer": "catch_up"}
            status, data, _ = self.request("POST", "/api/learning/waiting", body=body)
            self.assertEqual(400, self.request("POST", "/api/learning/waiting", body={**body, "answer": "yes"})[0])
        self.assertEqual(200, status)
        self.assertIn("Codex learns Claude Code's waiting chats", data["message"])
        start.assert_called_once_with(force=True)
        self.assertTrue(self.request("GET", "/api/learning")[1]["routing"][0]["covered"])

    def test_learning_shows_what_it_just_learned_and_learns_anyway(self) -> None:
        from knowitall2.learning import moments
        from knowitall2.learning.state import LearnerSettings, save_settings

        save_settings(LearnerSettings(enabled=True))
        request = {"transcript": str(self.root / "s.jsonl"), "session_id": "s", "agent": "claude-code",
                   "cwd": str(self.root / "work" / "homelab"), "reason": "commit", "detail": "1a2b3c4"}
        waiting = moments.add_news({"reason": "commit", "detail": "1a2b3c4", "status": "limit", "limit": 60,
                                    "folders": [request["cwd"]], "requests": [request]})
        moments.add_news({"reason": "session end", "status": "done", "folders": [request["cwd"]],
                          "saved": [{"id": "k-1", "text": "The router runs OpenWrt."}]})
        status, data, _ = self.request("GET", "/api/learning")
        self.assertEqual(200, status)
        latest, older = data["news"]
        self.assertEqual(("when the session ended", ["homelab"], False),
                         (latest["why"], latest["folders"], latest["can_learn_anyway"]))
        self.assertEqual(("after your commit 1a2b3c4", True), (older["why"], older["can_learn_anyway"]))
        self.assertNotIn("requests", older)  # session files stay out of the app
        self.assertEqual("done", self.request("GET", "/api/overview")[1]["learning"]["latest"]["status"])
        with mock.patch("knowitall2.hooks.maybe_start_learner", return_value=True) as start:
            status, data, _ = self.request("POST", f"/api/learning/news/{waiting['id']}/anyway", body={})
        self.assertEqual((200, "Learning it now."), (status, data["message"]))
        start.assert_called_once_with(requests=True)
        [again] = moments.pending_requests()
        self.assertEqual((True, "commit", request["transcript"]), (again["ignore_limit"], again["reason"],
                                                                   again["transcript"]))
        self.assertEqual(404, self.request("POST", "/api/learning/news/n-00000000/anyway", body={})[0])


class RouteTests(AppTestCase):
    def test_every_route_is_found_for_its_own_method(self) -> None:
        # Review 2026-10-04, U-H1: a GET listed first for a path made its POST answer 405.
        import re

        from knowitall2.app.server import _find_route

        for method, pattern, handler in api.ROUTES:
            if re.search(r"[\\^$*+?()\[\]{}|]", pattern):
                continue  # only plain paths: several routes share one
            with self.subTest(route=f"{method} {pattern}"):
                found, _ = _find_route(method, pattern)
                self.assertIs(found, handler)

    def test_learn_these_starts_catching_up(self) -> None:
        from knowitall2.learning import catchup

        with mock.patch.object(catchup, "catch_up", return_value=2) as started:
            status, data, _ = self.request("POST", "/api/learning/catch-up", body={"folder": "C:/work/homelab"})
        self.assertEqual((200, 2), (status, data.get("marked")), data)
        started.assert_called_once()
        self.assertEqual(405, self.request("POST", "/api/learning", body={})[0])  # a path known only for GET

    def test_catching_up_while_learning_runs_says_so_plainly(self) -> None:
        from knowitall2.learning import catchup
        from knowitall2.learning.state import LockBusy

        with mock.patch.object(catchup, "catch_up", side_effect=LockBusy("busy")):
            status, data, _ = self.request("POST", "/api/learning/catch-up", body={"folder": "C:/work/homelab"})
        self.assertEqual(400, status, data)
        self.assertIn("in progress", data["error"])


class QuestionScreenTests(AppTestCase):
    def test_questions_show_their_memories_and_answers_are_the_users_word(self) -> None:
        store, memory = self.memory()
        try:
            stated = memory.remember("Backups run at 02:00.", source="user").record
            newer = memory.remember("Backups run at 04:00.").record
            from knowitall2 import review

            review.ask_conflict(memory, stated, newer)
            [question] = store.open_questions(limit=5)
        finally:
            store.close()
        _, data, _ = self.request("GET", "/api/questions")
        # Learning is off in this home, so there is no background review: the question is for the user now.
        [shown] = data["for_you"]
        self.assertEqual([stated.id, newer.id], [item["id"] for item in shown["memories"]])
        self.assertEqual(("The newer one is right", "keep_both"), (shown["labels"][0]["label"], shown["not_sure"]))
        self.assertEqual(400, self.request("POST", f"/api/questions/{question['id']}/answer", body={"choice": "maybe"})[0])
        status, result, _ = self.request("POST", f"/api/questions/{question['id']}/answer", body={"choice": "not_sure"})
        self.assertEqual((200, 0), (status, result["remaining"]))
        _, after, _ = self.request("GET", "/api/questions")
        self.assertEqual(([], []), (after["for_you"], after["in_progress"]))
        self.assertEqual(("Both are right", "you"), (after["answered"][0]["answer_label"],
                                                     after["answered"][0]["settled_by"]))
        self.assertEqual(("active", "active"), tuple(self.request("GET", f"/api/memories/{item}")[1]["memory"]["status"]
                                                     for item in (stated.id, newer.id)))
        self.assertEqual(404, self.request("POST", "/api/questions/q-missing/answer", body={"choice": "use_new"})[0])


class KnowledgeScreenTests(AppTestCase):
    def test_server_inventory_uses_dated_facts_and_explicit_hosting(self) -> None:
        from knowitall2 import catalog

        now = "2026-12-11T12:00:00Z"
        store, memory = self.memory()
        try:
            ids = {}
            for name, kind, aliases in (
                ("vault-node", "server", ["vault-node.example.net", "192.0.2.42"]),
                ("archive-node", "server", []),
                ("Build service", "service", []),
                ("Storage service", "service", []),
                ("Mentioned service", "service", []),
            ):
                ids[name] = catalog.system_id_for(name)
                store.upsert_system(system_id=ids[name], name=name, kind=kind, aliases=aliases,
                                    area="Servers and virtual machines", now=now)
            host = ids["vault-node"]

            def file(name, text, facet, *, recorded="observed"):
                row = memory.remember(text, source=recorded).record
                store.set_note(row.id, headline=text, system_id=ids[name], facet=facet, written_by="catalog", now=now)
                return row.id

            address = file("vault-node", "vault-node (192.0.2.42) is the Ubuntu 24.04 host.", "about")
            latest = file("vault-node", "As of 2026-12-07, vault-node has 16 vCPUs and 32 GiB RAM.", "status")
            earlier = file("vault-node", "As of 2026-11-02, vault-node has 8 vCPUs and 16 GiB RAM.", "status")
            file("vault-node", "As of 2026-12-10, vault-node has 96 GiB RAM.", "status", recorded="inferred")
            file("vault-node", "On 2026-12-10, a container on vault-node reports 512 MiB RAM.", "status")
            file("vault-node", "As of 2026-12-10, vault-node is hosted on esx01, which has 128 GiB RAM.", "where")
            file("vault-node", "vault-node (formerly 192.0.2.40) is Ubuntu 24.04.", "where")
            file("vault-node", "2026-12-10, vault-node should be upgraded to the new release.", "status")
            file("vault-node", "2026-12-10, a network-disabled fixture on vault-node ran the tests.", "status")
            event = file("vault-node", "On December 8, 2026, the vault-node Docker engine moved to a new disk.", "where")
            service = file("Build service", "Build service runs on vault-node.", "where")
            storage = file("vault-node", "vault-node hosts Storage service.", "where")
            file("Storage service", "Storage service archives project files.", "about")
            file("Mentioned service", "Mentioned service was tested against vault-node.", "about")
            file("archive-node", "archive-node is at 192.0.2.50.", "access")
            file("archive-node", "archive-node is at 192.0.2.51.", "access")
            file("archive-node", "archive-node is Windows 11.", "about")
            file("archive-node", "archive-node is Ubuntu 24.04.", "about")
            file("archive-node", "archive-node has 8 vCPUs and 1 TB SSD.", "status")
        finally:
            store.close()

        _, directory, _ = self.request("GET", "/api/knowledge")
        group = next(area for area in directory["areas"] if area["area"] == directory["server_inventory"])
        entry = next(item for item in group["systems"] if item["id"] == host)
        summary = entry["inventory"]
        self.assertEqual(("192.0.2.42", address), (summary["address"]["value"], summary["address"]["source"]))
        self.assertEqual(["192.0.2.42"], [row["value"] for row in summary["addresses"]])
        self.assertEqual(("Ubuntu 24.04", "2026-12-07"), (summary["platform"]["value"], summary["observed_on"]))
        self.assertEqual([(ids["Build service"], service), (ids["Storage service"], storage)],
                         [(row["id"], row["source"]) for row in summary["services"]])
        archive = next(item["inventory"] for item in group["systems"] if item["id"] == ids["archive-node"])
        self.assertTrue(archive["address"]["uncertain"])
        self.assertTrue(archive["platform"]["uncertain"])
        _, archive_profile, _ = self.request("GET", f"/api/knowledge/{ids['archive-node']}?view=guide")
        self.assertNotIn("memory", archive_profile["inventory"]["facts"])

        _, profile, _ = self.request("GET", f"/api/knowledge/{host}?view=guide")
        inventory = profile["inventory"]
        memory_fact = inventory["facts"]["memory"]
        self.assertEqual(("32 GiB", "2026-12-07", latest),
                         (memory_fact["value"], memory_fact["date"], memory_fact["source"]))
        self.assertEqual([(earlier, "16 GiB")], [(row["source"], row["value"]) for row in memory_fact["alternatives"]])
        self.assertEqual([(event, "2026-12-08", "Storage")],
                         [(row["source"], row["date"], row["type"]) for row in inventory["work"]])
        self.assertIn(service, {row["id"] for row in inventory["sources"]})
        _, legacy, _ = self.request("GET", f"/api/knowledge/{host}")
        self.assertIn("facets", legacy)

    def test_library_guides_and_scoped_search_use_active_catalog_sources(self) -> None:
        from knowitall2 import catalog

        store, memory = self.memory()
        now = "2026-10-01T12:00:00Z"
        gitlab = catalog.system_id_for("Forge service")
        project = catalog.system_id_for("Board project")
        try:
            store.upsert_system(system_id=gitlab, name="Forge service", area="Code and deployment",
                                kind="service", aliases=["Team Forge"], now=now)
            store.upsert_system(system_id=project, name="Board project", area="Projects and practices",
                                kind="project", aliases=["Forge board"], now=now)
            backup = memory.remember("Forge service backups run every Friday in the evening.",
                                     source="observed").record
            old = memory.remember("Forge service backup archives formerly ran on Mondays.").record
            project_note = memory.remember("Board project uses Forge service. The project documents backup retention.",
                                           source="observed").record
            for record, system_id, headline in (
                (backup, gitlab, "Weekly backups"),
                (old, gitlab, "Old backup schedule"),
                (project_note, project, "Backup retention"),
            ):
                store.set_note(record.id, headline=headline, system_id=system_id, facet="howto",
                               written_by="catalog", now=now)
            store.retire(old.id, reason="old schedule", now=now)
        finally:
            store.close()

        _, directory, _ = self.request("GET", "/api/knowledge")
        self.assertTrue(directory["library"])
        entry = next(item for area in directory["areas"] for item in area["systems"] if item["id"] == gitlab)
        self.assertEqual((["Team Forge"], ["backup"], 1), (entry["aliases"], entry["sections"], entry["memories"]))
        _, profile, _ = self.request("GET", f"/api/knowledge/{gitlab}?view=guide")
        self.assertNotIn("facets", profile)
        [topic] = profile["guide"]["sections"]
        [passage] = topic["passages"]
        self.assertEqual(("Backups and recovery", backup.text, backup.id),
                         (topic["title"], passage["text"], passage["source"]["id"]))
        _, legacy, _ = self.request("GET", f"/api/knowledge/{gitlab}")
        self.assertEqual(backup.id, legacy["facets"][0]["memories"][0]["id"])
        self.assertIn("elsewhere", legacy)
        relation = profile["guide"]["related"][0]
        self.assertEqual((project, "Used by", project_note.id), (relation["id"], relation["label"], relation["source"]))

        _, matches, _ = self.request("GET", "/api/knowledge?search=Forge+backups&shelf=systems")
        self.assertEqual([backup.id], [source["id"] for source in matches["sources"]])
        self.assertEqual([(gitlab, "backup")], [(item["entry"]["id"], item["id"]) for item in matches["sections"]])
        _, matches, _ = self.request("GET", "/api/knowledge?search=Forge+backups")
        self.assertEqual(gitlab, matches["sections"][0]["entry"]["id"])
        _, matches, _ = self.request("GET", "/api/knowledge?search=Team+Forge&match=names")
        self.assertEqual(([gitlab], [], []), ([item["id"] for item in matches["entries"]],
                                               matches["sections"], matches["sources"]))
        _, matches, _ = self.request("GET", "/api/knowledge?search=Forge+backups&shelf=projects&match=sources")
        self.assertEqual([project_note.id], [source["id"] for source in matches["sources"]])

    def test_systems_are_listed_by_area_and_the_user_can_fill_in_or_ask(self) -> None:
        from knowitall2 import catalog

        store, memory = self.memory()
        try:
            record = memory.remember("vCenter vc01 is at 10.20.30.16.", source="observed").record
            system_id = catalog.system_id_for("vCenter")
            store.upsert_system(system_id=system_id, name="vCenter", area="Servers and virtual machines",
                                kind="service", aliases=["vc01"], now="2026-09-28T12:00:00Z")
            store.set_note(record.id, headline="Where vCenter is", system_id=system_id, facet="where",
                           written_by="catalog", now="2026-09-28T12:00:00Z")
        finally:
            store.close()
        _, listed, _ = self.request("GET", "/api/knowledge")
        [area] = listed["areas"]
        self.assertEqual(("Servers and virtual machines", "vCenter", "Partly known"),
                         (area["area"], area["systems"][0]["name"], area["systems"][0]["status"]["label"]))
        _, shown, _ = self.request("GET", f"/api/knowledge/{system_id}")
        self.assertEqual(["How agents reach it", "Where the sign-in is kept"], [item["label"] for item in shown["missing"]])
        status, told, _ = self.request("POST", f"/api/knowledge/{system_id}/tell",
                                       body={"facet": "signin", "text": "The vCenter sign-in is in Vaultwarden item vcenter."})
        self.assertEqual(200, status, told)
        status, asked, _ = self.request("POST", f"/api/knowledge/{system_id}/ask", body={"facet": "access"})
        self.assertEqual(200, status, asked)
        _, shown, _ = self.request("GET", f"/api/knowledge/{system_id}")
        self.assertEqual(["How agents reach it"], [item["label"] for item in shown["missing"]])
        self.assertEqual(["open"], [item["status"] for item in shown["requests"]])
        _, page, _ = self.request("GET", f"/api/memories?system={system_id}")
        self.assertEqual({"Where vCenter is", "The vCenter sign-in is in Vaultwarden item vcenter."},
                         {item["headline"] for item in page["items"]})
        self.assertEqual(400, self.request("POST", f"/api/knowledge/{system_id}/tell", body={"facet": "x", "text": "y"})[0])
        self.assertEqual(404, self.request("GET", "/api/knowledge/sys-000000000000")[0])
        # One agent looks for everything missing, right away.
        self.assertEqual(("Claude Code", None), (shown["search"]["engine"], shown["finding"]))
        self.assertIsInstance(shown["search"]["folder"], str)
        with mock.patch("knowitall2.learning.finder.start",
                        return_value={"started": True, "message": "An agent is looking now."}) as start:
            status, found, _ = self.request("POST", f"/api/knowledge/{system_id}/find-out", body={})
        self.assertEqual((200, True), (status, found["started"]))
        start.assert_called_once_with(system_id)
        self.assertEqual(404, self.request("POST", "/api/knowledge/sys-000000000000/find-out", body={})[0])


class ShortcutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "home"),
                                                        "XDG_DATA_HOME": str(self.root / "share"),
                                                        "XDG_CONFIG_HOME": str(self.root / "config")})
        self.environment.start()

    def tearDown(self) -> None:
        self.environment.stop()
        self.temporary.cleanup()

    def test_the_launcher_opens_the_app_from_this_installation(self) -> None:
        from knowitall2.app import shortcut

        text = shortcut.render_launcher()
        self.assertIn("from knowitall2.app import run", text)
        self.assertIn("run(background='--background' in sys.argv[1:])", text)
        self.assertIn(repr(str(Path(__file__).resolve().parents[1] / "src")), text)
        compile(text, "launcher", "exec")

    def windows(self, *, packaged: bool):
        """Fake Windows' folders and shortcut writer; ``packaged`` hides Start menu files as a package would."""

        from knowitall2.app import shortcut

        self.folders = (self.root / "Programs", self.root / "Desktop")
        self.scripts = []

        def powershell(script, failure=None):
            self.scripts.append(script)
            if "GetFolderPath" in script:
                return "\n".join(str(folder) for folder in self.folders) + "\n"
            Path(script.split("CreateShortcut('")[1].split("')")[0]).write_bytes(b"lnk")
            return ""

        self.packaged = packaged
        known = {shortcut.FOLDERID_PROGRAMS: str(self.folders[0]), shortcut.FOLDERID_DESKTOP: str(self.folders[1])}
        patches = [
            mock.patch.object(shortcut, "_known_folder", side_effect=known.get),
            mock.patch.object(shortcut, "_powershell", side_effect=powershell),
            mock.patch.object(shortcut, "in_package_storage",
                              side_effect=lambda path: self.packaged and path.parent == self.folders[0]),
            mock.patch("knowitall2.app.icon.ico_bytes", return_value=b"ico"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return shortcut

    def exists(self, place: int) -> bool:
        return (self.folders[place] / "KnowItAll2.lnk").is_file()

    def test_the_launcher_opens_the_app_from_this_installation(self) -> None:
        from knowitall2.app import shortcut

        text = shortcut.render_launcher()
        self.assertIn("from knowitall2.app import run", text)
        self.assertIn(repr(str(Path(__file__).resolve().parents[1] / "src")), text)
        compile(text, "launcher", "exec")

    @unittest.skipUnless(os.name == "nt", "Windows shortcuts")
    def test_setup_installs_the_start_menu_shortcut_once(self) -> None:
        shortcut = self.windows(packaged=False)
        changes = shortcut.install()
        self.assertTrue(self.exists(0))
        self.assertFalse(self.exists(1))
        self.assertIn("added KnowItAll2 to the Start menu", " ".join(changes))
        self.assertIn("pythonw.exe", self.scripts[-1])
        self.assertIn(str(shortcut.launcher_path()), self.scripts[-1])
        self.assertEqual([], shortcut.install())
        self.assertEqual((True, "in the Start menu"), shortcut.describe()[:2])
        (self.folders[0] / "KnowItAll2.lnk").unlink()
        self.assertEqual([], shortcut.install())  # deleted by the user: not made again
        self.assertFalse(self.exists(0))

    @unittest.skipUnless(os.name == "nt", "Windows shortcuts")
    def test_setup_starts_the_app_in_the_background_at_sign_in(self) -> None:
        shortcut = self.windows(packaged=False)
        changes = shortcut.install()
        startup = self.folders[0] / "Startup" / "KnowItAll2.lnk"
        self.assertTrue(startup.is_file())
        self.assertIn("in the background when you sign in", " ".join(changes))
        [script] = [script for script in self.scripts if str(startup) in script]
        self.assertIn(f'"{shortcut.launcher_path()}" --background', script)
        startup.unlink()
        self.assertEqual([], shortcut.install())  # deleted by the user: not made again
        self.assertFalse(startup.exists())

    @unittest.skipUnless(os.name == "nt", "Windows shortcuts")
    def test_a_hidden_startup_entry_is_finished_by_the_app(self) -> None:
        shortcut = self.windows(packaged=True)
        hidden = self.root / "Programs" / "Startup"
        with mock.patch.object(shortcut, "in_package_storage",
                               side_effect=lambda path: self.packaged and path.parent in (self.folders[0], hidden)):
            shortcut.install()
            self.assertEqual("pending", shortcut.load_state()["startup"])
            self.packaged = False
            finished = shortcut.install(from_app=True)
        self.assertIn("set the KnowItAll2 app to start in the background when you sign in", finished)
        self.assertEqual("created", shortcut.load_state()["startup"])

    @unittest.skipUnless(os.name == "nt", "Windows shortcuts")
    def test_inside_a_packaged_app_the_desktop_stands_in_until_the_app_first_runs(self) -> None:
        shortcut = self.windows(packaged=True)
        changes = shortcut.install()
        self.assertEqual((False, True), (self.exists(0), self.exists(1)))
        self.assertIn("adds itself to the Start menu", changes[-1])
        self.assertEqual([], shortcut.install())
        self.assertTrue(shortcut.describe()[0])
        self.assertEqual([], shortcut.install(from_app=True))  # still inside the package
        self.packaged = False  # opened from the desktop, through Explorer
        self.assertEqual(["added KnowItAll2 to the Start menu"], shortcut.install(from_app=True))
        self.assertTrue(self.exists(0))
        self.assertEqual([], shortcut.install(from_app=True))
        self.assertEqual((True, "in the Start menu"), shortcut.describe()[:2])

    @unittest.skipUnless(os.name == "nt", "Windows shortcuts")
    def test_a_lost_desktop_stand_in_is_reported_and_removal_is_respected(self) -> None:
        shortcut = self.windows(packaged=True)
        shortcut.install()
        (self.folders[1] / "KnowItAll2.lnk").unlink()
        ok, _, fix = shortcut.describe()
        self.assertFalse(ok)
        self.assertIn("your own terminal", fix)
        with self.assertRaises(shortcut.ShortcutError):
            shortcut.create()
        self.assertIn("did not add the Start menu shortcut yet", shortcut.create(desktop=True)[-1])
        self.assertEqual(4, len(shortcut.remove()))  # the desktop and Startup entries, the launcher and the icon
        self.assertFalse(shortcut._startup_shortcut().exists())
        self.assertEqual([], shortcut.install())
        self.assertEqual([], shortcut.install(from_app=True))
        self.assertFalse(self.exists(1) or shortcut.launcher_path().exists())
        self.assertEqual((True, "removed at your request"), shortcut.describe()[:2])
        self.packaged = False
        shortcut.create()
        self.assertTrue(self.exists(0))

    @unittest.skipUnless(os.name == "nt", "Windows shortcuts")
    def test_the_folders_come_from_windows_itself_or_else_from_powershell(self) -> None:
        shortcut = self.windows(packaged=False)
        self.assertEqual([folder / "KnowItAll2.lnk" for folder in self.folders], shortcut._windows_shortcuts())
        self.assertFalse(any("GetFolderPath" in script for script in self.scripts))
        self.folders = (self.root / "Programs José", self.root / "山田" / "Desktop")
        with mock.patch.object(shortcut, "_known_folder", return_value=None):
            self.assertEqual([folder / "KnowItAll2.lnk" for folder in self.folders], shortcut._windows_shortcuts())

    def test_powershell_text_quotes_every_kind_of_single_quote(self) -> None:
        from knowitall2.app import shortcut

        self.assertEqual("'O''Brien'", shortcut.quoted("O'Brien"))
        self.assertEqual("'O\u2019\u2019Brien \u2018\u2018a\u201a\u201a\u201b\u201b'",
                         shortcut.quoted("O\u2019Brien \u2018a\u201a\u201b"))

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell")
    def test_powershell_round_trips_any_name(self) -> None:
        # Read-only: PowerShell only echoes the text, and looks up where the desktop is.
        from knowitall2.app import shortcut

        for name in ("José", "山田", "O\u2019Brien", "C:/Users/O'Brien \u2018x\u2019/山田 José"):
            with self.subTest(name=name):
                self.assertEqual(name, shortcut._powershell("Write-Output " + shortcut.quoted(name)).strip())
        self.assertEqual(shortcut._powershell("[Environment]::GetFolderPath('Desktop')").strip(),
                         shortcut._known_folder(shortcut.FOLDERID_DESKTOP))

    def test_the_linux_menu_entry_runs_any_path(self) -> None:
        from knowitall2.app import shortcut

        self.assertEqual(r'"/opt/py 3/python3" "/home/o\\"b/\\$x/\\`y\\`/a\\\\b/100%%/app.pyw"',
                         shortcut.desktop_exec(["/opt/py 3/python3", '/home/o"b/$x/`y`/a\\b/100%/app.pyw']))

    @unittest.skipIf(os.name == "nt", "Linux menu entries")
    def test_a_linux_menu_entry_is_installed_once_and_removed(self) -> None:
        from knowitall2.app import shortcut

        entry = self.root / "share" / "applications" / "knowitall2.desktop"
        autostart = self.root / "config" / "autostart" / "knowitall2.desktop"
        self.assertIn("applications menu", " ".join(shortcut.install()))
        self.assertIn("Name=KnowItAll2", entry.read_text(encoding="utf-8"))
        self.assertIn('"--background"', autostart.read_text(encoding="utf-8"))
        self.assertEqual([], shortcut.install())
        self.assertTrue(shortcut.describe()[0])
        shortcut.remove()
        self.assertFalse(entry.exists() or autostart.exists())
        self.assertEqual([], shortcut.install())

    def test_setup_never_fails_because_of_the_shortcut(self) -> None:
        from knowitall2 import cli

        with mock.patch("knowitall2.app.shortcut.install", side_effect=OSError("disk full")):
            [note] = cli._install_app_shortcut()
        self.assertIn("knowitall2 app --shortcut", note)

    def test_the_app_records_finishing_its_start_menu_shortcut(self) -> None:
        with mock.patch("knowitall2.app.shortcut.install", return_value=["added KnowItAll2 to the Start menu"]):
            app_module._finish_shortcut()
        store = Store.open(database_path())
        try:
            [event] = store.events(kinds=["settings"])
        finally:
            store.close()
        self.assertEqual(("Added KnowItAll2 to the Start menu", "app"), (event["summary"], event["agent"]))


if __name__ == "__main__":
    unittest.main()
