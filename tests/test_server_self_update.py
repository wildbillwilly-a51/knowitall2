"""Updating the server itself from its dashboard: what a gateway offers, the updater's files, and the requests."""

import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import _support  # noqa: F401  (keeps the journal out of the real data home)
from test_server_admin import PASSWORD, Browser

from knowitall2 import __version__
from knowitall2.memory import MemoryInputError
from knowitall2.server import self_update
from knowitall2.server.self_update import SelfUpdate
from knowitall2.server.web import KnowItAll2Server
from knowitall2.store import SCHEMA_VERSION

PATH = "/dashboard/api/server/update"


class Gateway:
    """An update gateway: the given paths and bodies; anything else is a 404."""

    def __init__(self, test: unittest.TestCase) -> None:
        self.answers: dict[str, object] = {}
        self.asked: list[tuple[str, str | None]] = []
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                gateway.asked.append((self.path, self.headers.get("Authorization")))
                found = gateway.answers.get(self.path)
                if isinstance(found, int):
                    self.send_response(found)
                    self.send_header("Location", "/elsewhere")
                    self.end_headers()
                    return
                body = found if isinstance(found, bytes) else json.dumps(found).encode()
                self.send_response(404 if found is None else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_address[1]}"
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        test.addCleanup(thread.join, 5)
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)

    def offer(self, version: str, *, channel: str = "stable", sequence: int = 4, **changes) -> None:
        self.answers[f"/v1/channels/{channel}"] = {"schema": 1, "channel": channel, "version": version,
                                                   "sequence": sequence}
        self.answers[f"/v1/releases/{version}/{channel}/manifest.json"] = {
            "schema": 1, "product": "knowitall2", "channel": channel, "version": version, "sequence": sequence,
            "released": "2026-12-25T00:00:00Z", "notes": "Better <b>things</b>", **changes}


class SelfUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / "home"
        self.home.mkdir()
        self.product = Path(temporary.name) / "product.json"
        self.gateway = Gateway(self)
        self.write_product()

    def write_product(self, **changes) -> None:
        self.product.write_text(json.dumps({"schema": 1, "product": "knowitall2", "gateways": [self.gateway.address],
                                            "data_layout_file": "data-layout.json", **changes}), encoding="utf-8")

    def updates(self) -> SelfUpdate:
        # The version these releases are compared with, whatever version this checkout is.
        patch = mock.patch.object(self_update, "__version__", "1.4.0")
        patch.start()
        self.addCleanup(patch.stop)
        return SelfUpdate(self.home, self.product)

    def status(self, *, ago: int = 5, **changes) -> None:
        folder = self.home / "updates"
        folder.mkdir(exist_ok=True)
        moment = (datetime.now(timezone.utc) - timedelta(seconds=ago)).isoformat()
        (folder / "update-status.json").write_text(
            json.dumps({"state": "idle", "updated_at": moment, "heartbeat_at": moment, **changes}), encoding="utf-8")

    def test_without_a_usable_product_file_the_server_is_updated_by_hand(self) -> None:
        good = {"product": "knowitall2", "gateways": ["https://a.example"], "data_layout_file": "data-layout.json"}
        self.write_product(**good)
        self.assertIsNotNone(SelfUpdate(self.home, self.product).view())
        for content in (None, "", "[]", {**good, "gateways": None}, {**good, "product": 3},
                        {**good, "gateways": ["http://a.example", "https://a.example/path", 4]},
                        {**good, "updates_dir": "../out"}, {**good, "data_layout_file": "schema.json"},
                        {**good, "data_layout_file": None}):
            self.product.unlink(missing_ok=True)
            if content is not None:
                self.product.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
            updates = SelfUpdate(self.home, self.product)
            self.assertIsNone(updates.view(), content)
            updates.check()
            with self.assertRaises(MemoryInputError):
                updates.request("install", "9.0.0", by="keeper")
        self.assertEqual(list(self.home.iterdir()), [])

    def test_only_a_newer_version_is_offered(self) -> None:
        updates = self.updates()
        for version, offered in (("1.5.0", True), ("1.4.1", True), ("1.10.0", True), ("1.4.0", False), ("1.3.9", False),
                                 ("1.4.0-rc.9", False), ("1.5.0-rc.1", True)):
            self.gateway.offer(version)
            updates.check()
            view = updates.view()
            self.assertEqual(view["available"] is not None, offered, version)
            self.assertIsNone(view["check_failed"])
            self.assertTrue(view["checked_at"])
        self.assertEqual(view["available"]["notes"], "Better <b>things</b>")

    def test_nothing_published_is_not_a_failure(self) -> None:
        updates = self.updates()
        updates.check()
        self.assertEqual((updates.view()["available"], updates.view()["check_failed"]), (None, None))

    def test_a_gateway_that_answers_wrongly_offers_nothing(self) -> None:
        pointer = "/v1/channels/stable"
        updates = self.updates()

        def offered(**changes) -> None:
            self.gateway.answers.clear()
            self.gateway.offer("1.5.0")
            self.gateway.answers["/v1/releases/1.5.0/stable/manifest.json"].update(changes)

        cases = [
            lambda: offered(product="another"), lambda: offered(sequence=5),
            lambda: self.gateway.answers["/v1/releases/1.5.0/stable/manifest.json"].update({"version": "1.6.0"}),
            lambda: self.gateway.answers.update({pointer: b"not json"}),
            lambda: self.gateway.answers.update({pointer: b"[]"}),
            lambda: self.gateway.answers.update({pointer: b" " * (self_update.MAX_POINTER_BYTES + 1)}),
            lambda: self.gateway.answers.update({pointer: 302}), lambda: self.gateway.answers.update({pointer: 500}),
            lambda: self.gateway.answers.update({pointer: {"channel": "stable", "version": "../1", "sequence": 1}}),
            lambda: self.gateway.answers.update({pointer: {"channel": "beta", "version": "1.5.0", "sequence": 4}}),
            lambda: self.gateway.answers.update({pointer: {"channel": "stable", "version": "1.7.0", "sequence": 4}}),
        ]
        for number, case in enumerate(cases):
            offered()
            case()
            updates.check()
            view = updates.view()
            self.assertIsNone(view["available"], number)
            self.assertIn("127.0.0.1", view["check_failed"], number)
        self.assertNotIn("/elsewhere", [path for path, _ in self.gateway.asked])

    def test_the_next_gateway_is_asked_and_a_known_offer_outlives_a_failed_check(self) -> None:
        self.write_product(gateways=["http://127.0.0.1:9", self.gateway.address])
        self.gateway.offer("1.5.0")
        updates = self.updates()
        updates.check()
        self.assertEqual(updates.view()["available"]["version"], "1.5.0")
        self.assertIsNone(updates.view()["check_failed"])
        self.gateway.answers["/v1/channels/stable"] = 503
        updates.check()
        self.assertEqual(updates.view()["available"]["version"], "1.5.0")
        self.assertTrue(updates.view()["check_failed"])

    def test_the_settings_and_token_files_are_followed(self) -> None:
        self.status()
        folder = self.home / "updates"
        (folder / "update-settings.json").write_text('{"schema": 1, "channel": "beta", "origins": []}', encoding="utf-8")
        (folder / "update-token").write_text("a-token\n", encoding="utf-8")
        self.gateway.offer("1.5.0-rc.1", channel="beta")
        updates = self.updates()
        updates.check()
        self.assertEqual(updates.view()["available"]["channel"], "beta")
        self.assertEqual({token for _, token in self.gateway.asked}, {"Bearer a-token"})
        self.assertEqual(updates.request("install", "1.5.0-rc.1", by="keeper")["channel"], "beta")

    def test_an_install_request_is_what_the_updater_reads(self) -> None:
        self.status()
        self.gateway.offer("1.5.0")
        updates = self.updates()
        updates.check()
        updates.request("install", "1.5.0", by="keeper")
        written = json.loads((self.home / "updates" / "update-request.json").read_text(encoding="utf-8"))
        self.assertEqual(set(written), {"id", "action", "version", "channel", "requested_by", "requested_at"})
        self.assertEqual((written["action"], written["version"], written["channel"], written["requested_by"]),
                         ("install", "1.5.0", "stable", "keeper"))
        self.assertRegex(written["requested_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertTrue(updates.view()["requested"])
        with self.assertRaisesRegex(MemoryInputError, "already under way"):
            updates.request("install", "1.5.0", by="keeper")
        # The updater takes the file before its status names the request: still one update under way.
        (self.home / "updates" / "update-request.json").unlink()
        self.assertTrue(updates.view()["requested"])
        self.status(state="failed", request_id=written["id"], message="no")
        self.assertFalse(updates.view()["requested"])

    def test_requests_that_cannot_be_met_are_refused(self) -> None:
        self.gateway.offer("1.5.0")
        updates = self.updates()
        updates.check()
        with self.assertRaisesRegex(MemoryInputError, "not running"):
            updates.request("install", "1.5.0", by="keeper")
        self.status(ago=self_update.UPDATER_QUIET_SECONDS + 60)
        with self.assertRaisesRegex(MemoryInputError, "not running"):
            updates.request("install", "1.5.0", by="keeper")
        self.status()
        for action, version in (("install", "1.6.0"), ("rollback", "1.3.0"), ("remove", "1.5.0")):
            with self.assertRaises(MemoryInputError):
                updates.request(action, version, by="keeper")
        self.status(state="working", step="downloading", ago=600)
        self.assertEqual(updates.view()["working"]["step"], "downloading")
        with self.assertRaisesRegex(MemoryInputError, "already under way"):
            updates.request("install", "1.5.0", by="keeper")
        self.assertFalse((self.home / "updates" / "update-request.json").exists())

    def test_going_back_says_whether_the_data_goes_back_too(self) -> None:
        self_update.write_layout(self.home, opened=True)
        updates = self.updates()
        self.status(state="installed", version="1.4.0", **{"from": "1.3.0"},
                    rollback={"version": "1.3.0", "layout": SCHEMA_VERSION})
        view = updates.view()
        self.assertEqual(view["back"], {"version": "1.3.0", "restores_data": False})
        self.assertEqual((view["last"]["state"], view["last"]["from"]), ("installed", "1.3.0"))
        self.status(rollback={"version": "1.3.0", "layout": SCHEMA_VERSION - 1})
        self.assertTrue(updates.view()["back"]["restores_data"])
        self.assertEqual(updates.request("rollback", "1.3.0", by="keeper")["action"], "rollback")

    def test_a_damaged_status_is_an_updater_that_is_not_running(self) -> None:
        updates = self.updates()
        self.status()
        path = self.home / "updates" / "update-status.json"
        for content in ("", "[]", "{", '{"state": 4, "heartbeat_at": "soon", "rollback": 3}', "[" * 60000):
            path.write_text(content, encoding="utf-8")
            view = updates.view()
            self.assertFalse(view["updater"], content[:20])
            self.assertIsNone(view["back"])

    def test_an_update_that_was_cut_off_can_be_tried_again(self) -> None:
        self.gateway.offer("1.5.0")
        updates = self.updates()
        updates.check()
        started = (datetime.now(timezone.utc) - timedelta(minutes=9)).isoformat()
        self.status(state="working", step="restarting", updated_at=started)  # alive again, its last step long ago
        view = updates.view()
        self.assertIsNone(view["working"])
        self.assertEqual((view["updater"], view["last"]["state"]), (True, "interrupted"))
        updates.request("install", "1.5.0", by="keeper")

    def test_settings_the_updater_would_refuse_are_a_failed_check(self) -> None:
        self.gateway.offer("1.5.0")
        updates = self.updates()
        (self.home / "updates").mkdir()
        for settings in ("", "{}", '{"schema": 1, "channel": "nightly"}', '{"channel": "stable"}',
                         '{"schema": 1, "channel": "stable", "origins": ["http://a.example"]}'):
            (self.home / "updates" / "update-settings.json").write_text(settings, encoding="utf-8")
            updates.check()
            self.assertIn("update-settings.json", updates.view()["check_failed"], settings)
            self.assertIsNone(updates.view()["available"])

    def test_an_administrator_chooses_where_updates_come_from(self) -> None:
        self.status()
        other = Gateway(self)
        other.offer("1.6.0")
        self.gateway.offer("1.5.0")
        updates = self.updates()
        self.assertEqual(updates.view()["source"],
                         {"addresses": [self.gateway.address], "chosen": False, "own": [self.gateway.address], "key": False})
        updates.choose_source(f" {other.address}/ ", "upd1.secret\n")
        self.assertIsNone(updates.view()["available"])
        updates.check()
        shown = updates.view()
        self.assertEqual(shown["available"]["version"], "1.6.0")
        self.assertEqual(shown["source"], {"addresses": [other.address], "chosen": True, "own": [self.gateway.address], "key": True})
        self.assertNotIn("upd1.secret", json.dumps(shown))
        self.assertEqual({key for _, key in other.asked}, {"Bearer upd1.secret"})
        settings = self.home / "updates" / "update-settings.json"
        self.assertEqual(json.loads(settings.read_text(encoding="utf-8")),
                         {"schema": 1, "channel": "stable", "origins": [other.address]})
        # The key stays with its address, is forgotten on request, and never goes to another address.
        updates.choose_source(other.address)
        self.assertTrue(updates.view()["source"]["key"])
        updates.choose_source(other.address, "")
        self.assertFalse(updates.view()["source"]["key"])
        updates.choose_source(other.address, "upd1.secret")
        updates.choose_source(self.gateway.address)
        updates.check()
        self.assertEqual({key for _, key in self.gateway.asked}, {None})
        updates.choose_source("")
        self.assertFalse(settings.exists())
        self.assertEqual(updates.view()["source"]["addresses"], [self.gateway.address])
        # The channel is kept.
        settings.write_text('{"schema": 1, "channel": "beta"}', encoding="utf-8")
        updates.choose_source("")
        self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), {"schema": 1, "channel": "beta", "origins": []})

    def test_addresses_and_keys_that_cannot_be_used_change_nothing(self) -> None:
        self.status()
        updates = self.updates()
        for address in ("http://updates.example.com", "updates.example.com", "https://a.example/path", "https://me@a.example",
                        "https://a.example?x=1", "https://github.com", "https://github.com/owner", "https://github.com/owner/..",
                        "https://github.com/owner/repo/tree/main", "http://github.com/owner/repo", "https://a.example:port", 4, None,
                        ",".join(f"https://{number}.example" for number in range(9))):
            with self.subTest(address=address), self.assertRaises(MemoryInputError):
                updates.choose_source(address)
        for address, key in (("https://a.example", "two words"), ("https://a.example", "kéy"), ("https://a.example", 5),
                             ("https://a.example", "x" * 3000), ("https://github.com/owner/repo", "upd1.secret")):
            with self.subTest(key=key), self.assertRaises(MemoryInputError):
                updates.choose_source(address, key)
        self.status(state="working")
        with self.assertRaisesRegex(MemoryInputError, "under way"):
            updates.choose_source("https://a.example")
        self.assertEqual([path.name for path in (self.home / "updates").iterdir()], ["update-status.json"])

    def test_a_github_repository_offers_updates_and_never_sees_the_key(self) -> None:
        self.status()
        site = Gateway(self)
        site.offer("1.5.0")
        folder = "/owner/repo.x/app-updates/updates"
        site.answers = {f"{folder}/channels/stable.json": site.answers["/v1/channels/stable"],
                        f"{folder}/releases/1.5.0/stable/manifest.json": site.answers["/v1/releases/1.5.0/stable/manifest.json"]}
        updates = self.updates()
        with mock.patch.object(self_update, "GITHUB_FILES", site.address):
            updates.choose_source(f"{self.gateway.address}, https://GitHub.com/Owner/Repo.X.git", "upd1.secret")
            self.gateway.answers["/v1/channels/stable"] = 503
            updates.check()
        shown = updates.view()
        self.assertEqual(shown["available"]["version"], "1.5.0")
        self.assertEqual(shown["source"]["addresses"], [self.gateway.address, "https://github.com/owner/repo.x"])
        self.assertEqual({key for _, key in self.gateway.asked}, {"Bearer upd1.secret"})
        self.assertEqual({key for _, key in site.asked}, {None})

    def test_a_gateway_that_asks_for_a_key_is_named_as_such(self) -> None:
        self.status()
        self.gateway.answers["/v1/channels/stable"] = 401
        updates = self.updates()
        updates.check()
        self.assertIn("it asks for a key", updates.view()["check_failed"])
        updates.choose_source(self.gateway.address, "wrong")
        updates.check()
        self.assertIn("it did not accept the key", updates.view()["check_failed"])

    def test_an_answer_from_the_address_before_is_not_kept(self) -> None:
        self.status()
        self.gateway.offer("1.5.0")
        updates = self.updates()
        latest = updates._latest
        with mock.patch.object(updates, "_latest", side_effect=lambda *given: (updates.choose_source("https://a.example"), latest(*given))[1]):
            updates.check()
        self.assertEqual((updates.view()["available"], updates.view()["checked_at"]), (None, None))

    def test_a_key_entered_during_a_check_is_not_sent_to_the_addresses_before(self) -> None:
        second, new = Gateway(self), Gateway(self)
        updates = SelfUpdate(self.home, self.product)
        updates.choose_source(f"{self.gateway.address} {second.address}")
        fetch = updates._fetch

        def slow(origin: str, *given: object) -> object:
            if origin == self.gateway.address:
                updates.choose_source(new.address, "upd1.new")
                raise self_update.UpdateError("it did not answer")
            return fetch(origin, *given)

        with mock.patch.object(updates, "_fetch", side_effect=slow):
            updates.check()
        self.assertEqual({key for _, key in second.asked}, {None})
        updates.check()
        self.assertEqual({key for _, key in new.asked}, {"Bearer upd1.new"})

    def test_a_key_is_only_paired_with_the_address_it_was_saved_for(self) -> None:
        updates = SelfUpdate(self.home, self.product)
        updates.choose_source("https://a.example")
        key, changed = updates._key, []

        def between() -> str:  # the setup script, another process, changes both while they are being read
            if not changed:
                changed.append(updates.choose_source("https://b.example", "upd1.b"))
            return key()

        with mock.patch.object(updates, "_key", side_effect=between), mock.patch.object(updates, "_source_view", return_value={"addresses": []}):
            self.assertEqual(updates._source_and_key(), (["https://b.example"], "stable", "upd1.b"))

    def test_an_image_without_an_address_waits_for_one(self) -> None:
        self.status()
        self.write_product(gateways=[])
        updates = self.updates()
        updates.check()
        shown = updates.view()
        self.assertEqual((shown["source"]["addresses"], shown["checked_at"], shown["check_failed"]), ([], None, None))
        self.gateway.offer("1.5.0")
        updates.choose_source(self.gateway.address)
        updates.check()
        self.assertEqual(updates.view()["available"]["version"], "1.5.0")

    def test_text_that_cannot_be_sent_on_is_repaired(self) -> None:
        self.gateway.offer("1.5.0", notes="new \ud800 things", released="\udfff")
        self.status(state="failed", message="no \ud800 luck")
        updates = self.updates()
        updates.check()
        view = updates.view()
        json.dumps(view, ensure_ascii=False).encode("utf-8")
        self.assertEqual((view["available"]["notes"], view["last"]["message"]), ("new ? things", "no ? luck"))

    def test_a_marker_that_cannot_be_written_stops_only_a_server_that_needs_it(self) -> None:
        (self.home / self_update.LAYOUT_FILE).mkdir()  # nothing can replace a folder with a file
        KnowItAll2Server(self.home, port=0).server_close()
        with mock.patch.dict("os.environ", {"KNOWITALL2_UPDATE_PRODUCT": str(self.product)}):
            with self.assertRaises(OSError):
                KnowItAll2Server(self.home, port=0)

    def test_the_layout_marker_is_written_first_and_corrected_once_the_data_is_open(self) -> None:
        path = self.home / self_update.LAYOUT_FILE
        self_update.write_layout(self.home, opened=False)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"layout": SCHEMA_VERSION})
        path.write_text(json.dumps({"layout": SCHEMA_VERSION + 1}), encoding="utf-8")
        self_update.write_layout(self.home, opened=False)
        self.assertEqual(self_update.read_layout(self.home), SCHEMA_VERSION + 1)
        KnowItAll2Server(self.home, port=0).server_close()
        self.assertEqual(self_update.read_layout(self.home), SCHEMA_VERSION)
        for damaged in ("", '{"layout": "5"}', '{"layout": true}', '{"layout": 1}'):
            path.write_text(damaged, encoding="utf-8")
            self_update.write_layout(self.home, opened=False)
            self.assertEqual(self_update.read_layout(self.home), SCHEMA_VERSION, damaged)
        path.unlink()
        seen = []
        with mock.patch("knowitall2.server.web.open_store", side_effect=lambda _: seen.append(path.is_file()) or 1 / 0):
            with self.assertRaises(ZeroDivisionError):
                KnowItAll2Server(self.home, port=0)
        self.assertEqual(seen, [True])

    def test_the_dashboard_checks_installs_and_goes_back(self) -> None:
        with mock.patch.dict("os.environ", {"KNOWITALL2_UPDATE_PRODUCT": str(self.product)}):
            server = KnowItAll2Server(self.home, port=0)
        never = mock.patch.object(self_update, "CHECK_DELAY_SECONDS", 3600)  # only this test checks
        never.start()
        self.addCleanup(never.stop)
        thread = threading.Thread(target=server.serve, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.stop)
        browser = Browser(server.port)
        self.assertEqual(browser.request("POST", PATH, {"action": "check"})[0], 401)
        self.assertEqual(browser.request("POST", "/admin/api/setup", {
            "username": "keeper", "new_password": PASSWORD, "setup_code": server.setup_code})[0], 200)
        self.assertEqual(browser.request("POST", PATH, {"action": "check"}, form=False)[0], 403)
        self.assertEqual(browser.request("POST", PATH, {"action": "check"}, origin="https://elsewhere")[0], 403)
        self.assertEqual(browser.request("GET", PATH)[0], 405)
        self.gateway.offer("99.0.0")
        self.status(rollback={"version": "0.1.0", "layout": SCHEMA_VERSION})
        for body in ({}, {"action": "install"}, {"action": "check", "version": "99.0.0"}, {"action": ["install"], "version": "1"},
                     {"action": "install", "version": "99.0.0"}):  # nothing was checked yet
            self.assertEqual(browser.request("POST", PATH, body)[0], 400, body)
        for body in ({"action": "source"}, {"action": "source", "address": "http://a.example"},
                     {"action": "source", "address": "", "version": "1"}, {"action": "source", "address": "", "key": 4}):
            self.assertEqual(browser.request("POST", PATH, body)[0], 400, body)
        status, answer, _ = browser.request("POST", PATH, {"action": "source", "address": self.gateway.address, "key": None})
        self.assertEqual((status, answer["server_update"]["source"]["chosen"], answer["server_update"]["available"]["version"]),
                         (200, True, "99.0.0"))
        status, answer, _ = browser.request("POST", PATH, {"action": "check"})
        self.assertEqual((status, answer["server_update"]["available"]["version"]), (200, "99.0.0"))
        shown = browser.request("GET", "/dashboard/api/overview")[1]["server_update"]
        self.assertEqual((shown["version"], shown["back"]["version"]), (__version__, "0.1.0"))
        status, answer, _ = browser.request("POST", PATH, {"action": "install", "version": "99.0.0"})
        self.assertEqual((status, answer["server_update"]["requested"]), (200, True))
        request = self.home / "updates" / "update-request.json"
        self.assertEqual(json.loads(request.read_text(encoding="utf-8"))["requested_by"], "keeper")
        request.unlink()
        self.status(rollback={"version": "0.1.0", "layout": SCHEMA_VERSION}, state="failed",
                    request_id=server.self_update._asked["id"])
        self.assertEqual(browser.request("POST", PATH, {"action": "rollback", "version": "0.1.0"})[0], 200)
        self.assertEqual(json.loads(request.read_text(encoding="utf-8"))["action"], "rollback")

    def test_a_server_without_an_updater_says_nothing_about_updating(self) -> None:
        server = KnowItAll2Server(self.home, port=0)
        self.addCleanup(server.server_close)
        self.assertIsNone(server.self_update.view())


if __name__ == "__main__":
    unittest.main()
