"""Other programs' keys: each does only what its owner chose, and finds only what was shared with it."""

import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

import _support  # noqa: F401  (keeps the journal out of the real data home)

from test_server_admin import PASSWORD, Browser

from knowitall2.memory import Memory, MemoryInputError
from knowitall2.server import accounts, backups, exchange, open_store, programs
from knowitall2.server.web import ROUTES, KnowItAll2Server

NOW, LATER = "2026-10-01T12:00:00Z", "2026-10-01T12:05:00Z"


class ProgramTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "server.db"
        self.store = open_store(self.path)
        self.addCleanup(self.store.close)
        self.memory = Memory(self.store, agent="codex", clock=lambda: NOW)

    def save(self, text: str, **more) -> str:
        return self.memory.remember(text, detect_project=False, **more).record.id

    def share(self, record_id: str, now: str = NOW) -> None:
        programs.share(self.store, record_id, text=self.store.get(record_id).text, by="keeper", now=now)

    def program(self, *rights: str) -> dict:
        made = programs.new_code(self.store, "Console", list(rights), now=NOW)
        key, _ = programs.redeem(self.store, made["code"], now=NOW)
        return programs.authenticate(self.store, key, now=NOW)

    def found(self, query: str, *, everything: bool = False) -> list[str]:
        return [item["id"] for item in programs.search(self.store, query, everything=everything)]

    def test_a_code_works_once_and_the_key_stops_with_the_program(self) -> None:
        made = programs.new_code(self.store, "Console", ["shared"], now=NOW)
        key, program = programs.redeem(self.store, made["code"].lower(), now=NOW)
        with self.assertRaises(accounts.AccountError):
            programs.redeem(self.store, made["code"], now=NOW)
        self.assertEqual(["shared"], programs.authenticate(self.store, key, now=NOW)["rights"])
        self.assertTrue(programs.set_rights(self.store, program["id"], ["add"]))
        self.assertEqual(["add"], programs.authenticate(self.store, key, now=NOW)["rights"], "at once")
        self.assertTrue(programs.remove(self.store, program["id"], now=NOW))
        self.assertIsNone(programs.authenticate(self.store, key, now=NOW))
        late = programs.new_code(self.store, "Console", ["shared"], now=NOW)
        with self.assertRaises(accounts.AccountError):
            programs.redeem(self.store, late["code"], now="2026-10-01T12:15:00Z")
        for name, rights in (("", ["shared"]), ("Console", []), ("Console", ["copy"])):
            with self.assertRaises(accounts.AccountError):
                programs.new_code(self.store, name, rights, now=NOW)

    def test_a_program_is_no_agent_and_an_agent_is_no_program(self) -> None:
        made = programs.new_code(self.store, "Console", list(programs.RIGHTS), now=NOW)
        with self.assertRaises(accounts.AccountError):
            accounts.redeem(self.store, made["code"], agent="codex", computer=None, version=None, now=NOW)
        key, _ = programs.redeem(self.store, made["code"], now=NOW)
        self.assertIsNone(accounts.authenticate(self.store, key, now=NOW))
        agent, _ = accounts.redeem(self.store, accounts.new_join_code(self.store, "PC", now=NOW)["code"], agent="codex",
                                   computer=None, version=None, now=NOW)
        self.assertIsNone(programs.authenticate(self.store, agent, now=NOW))

    def test_only_what_is_shared_is_found(self) -> None:
        shared, private = self.save("The print spooler hangs after a driver update"), self.save("The print spooler hangs at home")
        self.assertEqual([], self.found("print spooler hangs"))
        self.share(shared)
        self.assertEqual([shared], self.found("print spooler hangs"))
        self.assertEqual({shared, private}, set(self.found("print spooler hangs", everything=True)))
        one = programs.search(self.store, "print spooler", everything=False)[0]
        self.assertNotIn("project", one)
        self.assertNotIn("agent", one)
        self.assertTrue(programs.end_sharing(self.store, shared))
        self.assertEqual([], self.found("print spooler hangs"))
        with self.assertRaises(accounts.AccountError):
            programs.share(self.store, "k-0000000000", text="", by="keeper", now=NOW)
        with self.assertRaises(MemoryInputError):
            self.found("the of")

    def test_what_replaces_a_shared_memory_is_not_shared(self) -> None:
        old = self.save("The router restarts at 02:00", source="observed")
        self.share(old)
        new = self.memory.remember("The router restarts at 03:00", source="observed", replaces=old, detect_project=False).record.id
        self.assertEqual([], self.found("router restarts"))
        listed = programs.shared(self.store)
        self.assertEqual((1, False, new), (len(listed), listed[0]["found"], listed[0]["now"]["id"]))
        self.share(new, LATER)
        self.assertEqual([new], self.found("router restarts"))
        self.assertEqual([new], [item["id"] for item in programs.shared(self.store)])
        # The same memory with other words, as a change from a computer can bring.
        self.store.connection.execute("UPDATE records SET text = 'The router password is kept at home' WHERE id = ?", (new,))
        self.assertEqual([], self.found("router"))

    def test_only_the_words_that_were_read_are_shared(self) -> None:
        one = self.save("The scanner needs its old driver")
        self.store.connection.execute("UPDATE records SET text = 'The safe is behind the scanner' WHERE id = ?", (one,))
        for text in ("The scanner needs its old driver", None):
            with self.assertRaises(accounts.AccountError):
                programs.share(self.store, one, text=text, by="keeper", now=NOW)
        self.assertEqual([], self.found("scanner"))

    def test_a_memory_put_back_from_a_backup_gives_no_program_its_rights_back(self) -> None:
        home, restored = self.path.parent, self.path.with_name("backup.db")
        exchange.begin_run(self.store, home, now=NOW)
        program, waiting = self.program("shared", "everything"), programs.new_code(self.store, "Other", ["everything"], now=NOW)
        shared = self.save("The print spooler hangs after a driver update")
        self.share(shared)
        exchange.begin_run(self.store, home, now=NOW)
        rights = lambda store: {item["id"]: item["rights"] for item in programs.programs(store)}
        self.assertEqual({program["id"]: ["shared", "everything"]}, rights(self.store), "an ordinary start changes nothing")
        backups.copy_database(self.path, restored)
        rights_were = rights(self.store)
        programs.remove(self.store, program["id"], now=NOW)
        programs.end_sharing(self.store, shared)
        store = open_store(restored)
        self.addCleanup(store.close)
        self.assertEqual({program["id"]: []}, rights(store), "in the copy itself, whatever server starts it")
        self.assertEqual({program["id"]: ["shared", "everything"]}, rights_were, "the running one keeps them")
        with self.assertRaises(accounts.AccountError):
            programs.redeem(store, waiting["code"], now=LATER)
        exchange.begin_run(store, home, now=LATER)
        self.assertTrue(programs.set_rights(store, program["id"], ["shared"]))
        exchange.begin_run(store, home, now=LATER)
        exchange.begin_run(store, home, now=LATER)
        self.assertEqual({program["id"]: ["shared"]}, rights(store), "only once")
        # A copy of the files made by something else.
        (home / exchange.RUN_MARKER).unlink()
        exchange.begin_run(store, home, now=LATER)
        self.assertEqual({program["id"]: []}, rights(store))

    def test_a_private_lesson_is_saved_and_not_shared(self) -> None:
        program, text = self.program("add"), "The study printer needs its old driver"
        made = programs.add_lesson(self.store, program, text, private=True, now=NOW)
        self.assertEqual("added", made["result"])
        self.assertEqual([], self.found("study printer driver"))
        self.assertEqual([made["id"]], self.found("study printer driver", everything=True))
        self.assertEqual({"result": "known", "id": None}, programs.add_lesson(self.store, program, text, now=LATER),
                         "sent again without that, it stays private")
        self.assertEqual([], self.found("study printer driver"))

    def test_a_lesson_is_the_programs_own_and_found_by_agents(self) -> None:
        program = self.program("add")
        text = "Print Spooler on Windows stopped again and again; clearing its folder fixed it"
        first = programs.add_lesson(self.store, program, text, now=NOW)
        self.assertEqual("added", first["result"])
        row = self.store.get(first["id"])
        self.assertEqual(("lesson", "global", "unverified", "Console", "agent"),
                         (row.kind, row.scope, row.verification, row.source_agent, row.source_kind))
        self.assertIn(first["id"], self.memory.recall("spooler stopped"))
        self.assertEqual([], self.found("spooler stopped"))
        found = programs.search(self.store, "spooler stopped", everything=False, program_id=program["id"])
        self.assertEqual([first["id"]], [item["id"] for item in found])
        self.assertEqual({"result": "known", "id": first["id"]}, programs.add_lesson(self.store, program, text, now=LATER))
        with self.assertRaises(MemoryInputError):
            programs.add_lesson(self.store, program, "Sign in with password=hunter2hunter2", now=NOW)
        with self.assertRaises(MemoryInputError):
            programs.add_lesson(self.store, program, "x" * 2001, now=NOW)

    def test_a_lesson_that_is_known_already_shares_and_confirms_nothing(self) -> None:
        private = self.save("The backup of the office runs at night")
        before = self.store.get(private)
        self.assertEqual({"result": "known", "id": None},
                         programs.add_lesson(self.store, self.program("add"), before.text, now=LATER))
        self.assertEqual(before, self.store.get(private))
        self.assertEqual([], self.found("backup office"))

    def test_a_program_cannot_fill_the_memory(self) -> None:
        program = self.program("add")
        for number in range(programs.ADDED_PER_DAY):
            added = programs.add_lesson(self.store, program, f"Lesson about machine number {number}", now=NOW)
            programs.end_sharing(self.store, added["id"])
        count = self.store.count_active(project_id=None, scope="everywhere")
        with self.assertRaises(accounts.AccountError):
            programs.add_lesson(self.store, program, "One more lesson", now=LATER)
        self.assertEqual(count, self.store.count_active(project_id=None, scope="everywhere"))
        self.assertEqual("added", programs.add_lesson(self.store, program, "One more lesson", now="2026-10-02T12:00:01Z")["result"])

    def test_a_copy_for_a_computer_holds_the_lesson_but_no_programs(self) -> None:
        lesson = programs.add_lesson(self.store, self.program("add"), "A lesson for every computer", now=NOW)["id"]
        self.assertTrue(self.store.connection.execute("SELECT 1 FROM changes WHERE key = ?", (lesson,)).fetchone(),
                        "so the computers get it")
        target = self.path.with_name("copy.db")
        exchange.make_copy(self.path, target)
        copy = sqlite3.connect(str(target))
        self.addCleanup(copy.close)
        self.assertEqual([], copy.execute("SELECT name FROM sqlite_master WHERE name LIKE 'server%'").fetchall())
        self.assertTrue(copy.execute("SELECT 1 FROM records WHERE id = ?", (lesson,)).fetchone())


class ProgramServerCase(unittest.TestCase):
    """An isolated HTTP server and owner session for program API tests."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.server = KnowItAll2Server(Path(temporary.name) / "home", port=0)
        thread = threading.Thread(target=self.server.serve, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.stop)
        self.browser = Browser(self.server.port)
        status, _, _ = self.browser.request("POST", "/admin/api/setup", {
            "username": "keeper", "new_password": PASSWORD, "setup_code": self.server.setup_code})
        self.assertEqual(200, status)

    def admin(self, path: str, body: dict) -> dict:
        status, data, _ = self.browser.request("POST", f"/admin/api/{path}", body)
        self.assertEqual(200, status, data)
        return data

    def call(self, method: str, path: str, body: dict | None = None, key: str | None = None) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        try:
            headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})}
            connection.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()


class ProgramRouteTests(ProgramServerCase):
    def test_a_program_reaches_its_own_addresses_and_none_of_the_others(self) -> None:
        made = self.admin("programs/add", {"name": "Console", "rights": ["shared", "add", "everything"]})
        status, joined = self.call("POST", "/api/v1/program/join", {"code": made["code"]})
        self.assertEqual((200, ["shared", "add", "everything"]), (status, joined["program"]["rights"]))
        key = joined["key"]
        open_to_all = {"/api/v1/health", "/api/v1/join", "/api/v1/program/join"}
        others = [(method, path) for method, path in ROUTES
                  if path.startswith("/api/") and path not in open_to_all and not path.startswith("/api/v1/program")]
        self.assertGreater(len(others), 10)
        for method, path in others:
            body = {"operations": [], "uses": [], "history_tokens": 1} if method == "POST" else None
            self.assertEqual(401, self.call(method, path, body, key)[0], f"{method} {path}")
        for method, path in (("GET", "/admin/api/overview"), ("POST", "/admin/api/shared/find"), ("GET", "/admin/api/backup")):
            self.assertEqual(401, self.call(method, path, {} if method == "POST" else None, key)[0], path)
        for path in ("search", "lessons"):
            self.assertEqual(401, self.call("POST", f"/api/v1/program/{path}", {"query": "a", "text": "a"})[0], "without a key")

    def test_each_right_counts_by_itself_from_the_next_request(self) -> None:
        made = self.admin("programs/add", {"name": "Console", "rights": ["add"]})
        joined = self.call("POST", "/api/v1/program/join", {"code": made["code"]})[1]
        key, program = joined["key"], joined["program"]["id"]
        status, added = self.call("POST", "/api/v1/program/lessons", {"text": "Clearing the queue folder fixed the printer"}, key)
        self.assertEqual((200, "added"), (status, added["result"]))
        self.assertEqual((200, "added"), (lambda made: (made[0], made[1]["result"]))(self.call(
            "POST", "/api/v1/program/lessons/private", {"text": "The printer queue of the study is slow"}, key)))
        self.assertEqual(400, self.call("POST", "/api/v1/program/lessons", {"text": "A printer queue at home", "private": True}, key)[0],
                         "never shared because it was sent to the wrong address")
        search = {"query": "printer queue"}
        self.assertEqual(403, self.call("POST", "/api/v1/program/search", search, key)[0])
        self.admin("programs/rights", {"id": program, "rights": ["shared"]})
        status, answer = self.call("POST", "/api/v1/program/search", search, key)
        self.assertEqual((200, [added["id"]]), (status, [item["id"] for item in answer["found"]]))
        self.assertEqual(403, self.call("POST", "/api/v1/program/search", {**search, "everything": True}, key)[0])
        for path in ("/api/v1/program/lessons", "/api/v1/program/lessons/private"):
            self.assertEqual(403, self.call("POST", path, {"text": "Another lesson"}, key)[0])
        self.assertEqual(400, self.call("POST", "/api/v1/program/search", {"query": ""}, key)[0])
        self.assertEqual(["shared"], self.call("GET", "/api/v1/program", key=key)[1]["program"]["rights"])
        self.admin("programs/remove", {"id": program})
        self.assertEqual(401, self.call("GET", "/api/v1/program", key=key)[0])

    def test_the_owner_shares_and_stops_sharing(self) -> None:
        store = self.server.open()
        try:
            own = Memory(store).remember("The scanner needs its old driver", detect_project=False).record.id
        finally:
            store.close()
        [seen] = self.admin("shared/find", {"query": "scanner driver"})["found"]
        self.assertEqual(own, seen["id"])
        self.assertEqual(400, self.browser.request("POST", "/admin/api/shared/add", {"id": own})[0], "not without its words")
        self.admin("shared/add", {"id": own, "text": seen["text"]})
        made = self.admin("programs/add", {"name": "Console", "rights": ["shared", "add"]})
        key = self.call("POST", "/api/v1/program/join", {"code": made["code"]})[1]["key"]
        lesson = self.call("POST", "/api/v1/program/lessons", {"text": "The scanner works after a restart"}, key)[1]["id"]
        find = lambda: {item["id"] for item in self.call("POST", "/api/v1/program/search", {"query": "scanner"}, key)[1]["found"]}
        self.assertEqual({own, lesson}, find())
        listed = self.browser.request("GET", "/admin/api/overview")[1]
        self.assertEqual({(own, "keeper"), (lesson, "Console")},
                         {(item["id"], item["shared_by"]) for item in listed["shared"]})
        self.assertNotIn("key", json.dumps(listed["programs"]))
        for one in (own, lesson):
            self.admin("shared/end", {"id": one})
        self.assertEqual(set(), find())
        store = self.server.open()
        try:
            self.assertEqual(("active", "active"), (store.get(own).status, store.get(lesson).status))
        finally:
            store.close()

    def test_changes_need_the_page_itself(self) -> None:
        for path in ("programs/add", "programs/rights", "programs/remove", "programs/cancel", "shared/find", "shared/add",
                     "shared/set", "shared/end"):
            self.assertEqual(403, self.browser.request("POST", f"/admin/api/{path}", {}, form=False)[0], path)

    def test_guessing_codes_is_slowed_down(self) -> None:
        answers = [self.call("POST", "/api/v1/program/join", {"code": "AAAA-BBBB-CCCC-DDDD"})[0] for _ in range(6)]
        self.assertEqual([400] * 5 + [429], answers)


if __name__ == "__main__":
    unittest.main()
