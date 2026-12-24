"""Did it help? The results of reading real chats, kept as data (``samples``), and the app route that shows them."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _support  # noqa: F401
from test_app import AppTestCase

from knowitall2 import samples
from knowitall2.cli import main
from knowitall2.paths import database_path
from knowitall2.store import Store

GOOD = {
    "format": 1, "id": "2027-01", "from": "2027-01-04", "to": "2027-01-10", "method": "a judge, its rules",
    "chats_available": 30, "notes": ["Only two chats were long."],
    "agents": {"codex": {"chats": 12, "needs": 200, "offered": 80, "acted_on": 70, "in_time": 60, "held_missed": 90,
                         "questions": 1, "wrong": 9, "wrong_acted": 2}},
}


def changed(**fields):
    return {**copy.deepcopy(GOOD), **fields}


def counts(**fields):
    return changed(agents={"codex": {**GOOD["agents"]["codex"], **fields}})


class SampleTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "home")})
        environment.start()
        self.addCleanup(environment.stop)

    def file(self, content, name: str = "results.json") -> Path:
        path = self.root / name
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def run_cli(self, *arguments: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(arguments))
        return code, out.getvalue(), err.getvalue()

    def test_a_later_sample_is_shown_first_without_a_code_change(self) -> None:
        samples.add(self.file(GOOD))
        samples.add(self.file(changed(id="2026-12", **{"from": "2026-12-01", "to": "2026-12-08"})))
        samples.add(self.file(changed(id="2027-02", **{"from": "2027-02-01", "to": "2027-02-08"})))
        found, unreadable = samples.load()
        self.assertEqual(["2027-02", "2027-01", "2026-12"], [sample["id"] for sample in found])
        self.assertEqual([], unreadable)

    def test_numbers_that_cannot_be_right_are_refused(self) -> None:
        wrong = {
            "another format": changed(format=2), "a path as id": changed(id="../x"), "no id": changed(id=None),
            "ends before it starts": changed(to="2027-01-03"), "no such day": changed(to="2027-02-30"),
            "no agents": changed(agents={}), "agents a list": changed(agents=[1]), "no method": changed(method=" "),
            "fewer chats than read": changed(chats_available=11), "notes text": changed(notes="x"),
            "offered over needs": counts(offered=201), "used over offered": counts(acted_on=81),
            "in time over used": counts(in_time=71), "acted over wrong": counts(wrong_acted=10),
            "questions over needs": counts(questions=201), "more than all": counts(held_missed=121),
            "missing": changed(agents={"codex": {"chats": 1}}), "negative": counts(wrong=-1), "true": counts(questions=True),
            "a share": counts(offered=0.4), "no chats": counts(chats=0), "a list": [GOOD], "not JSON": "{",
        }
        for name, content in wrong.items():
            with self.subTest(name), self.assertRaises(samples.SampleError):
                samples.add(self.file(content))
        self.assertFalse(samples.folder().exists())

    def test_only_what_the_page_uses_is_kept(self) -> None:
        extra = counts(secret_words=1)
        extra["chat_names"] = ["codex-1"]
        samples.add(self.file(extra))
        kept = json.loads((samples.folder() / "2027-01.json").read_text(encoding="utf-8"))
        self.assertEqual(GOOD, kept)

    def test_kept_results_are_replaced_only_when_asked(self) -> None:
        samples.add(self.file(GOOD))
        samples.add(self.file(GOOD))   # the same again is fine
        with self.assertRaisesRegex(samples.SampleError, "already kept"):
            samples.add(self.file(counts(questions=0)))
        self.assertEqual(1, samples.load()[0][0]["agents"]["codex"]["questions"])
        samples.add(self.file(counts(questions=0)), replace=True)
        self.assertEqual(0, samples.load()[0][0]["agents"]["codex"]["questions"])

    def test_a_damaged_file_is_named_and_the_others_still_show(self) -> None:
        samples.add(self.file(GOOD))
        (samples.folder() / "broken.json").write_text("{", encoding="utf-8")
        (samples.folder() / "copy.json").write_text(json.dumps(GOOD), encoding="utf-8")
        found, unreadable = samples.load()
        self.assertEqual(["2027-01"], [sample["id"] for sample in found])
        self.assertEqual(["broken.json", "copy.json"], [item["file"] for item in unreadable])

    def test_the_command_keeps_and_shows_a_sample(self) -> None:
        code, out, _ = self.run_cli("did-it-help")
        self.assertEqual((0, True), (code, "No sample" in out))
        self.assertEqual(0, self.run_cli("did-it-help", "add", str(self.file(GOOD)))[0])
        code, out, _ = self.run_cli("did-it-help")
        self.assertIn("codex: 12 chats, 200 needs; right information offered 40%, acted on 35%, in time 30%", out)
        self.assertIn("not proof", out)
        code, _, err = self.run_cli("did-it-help", "add", str(self.root / "missing.json"))
        self.assertEqual((1, True), (code, "Not kept" in err))

    def test_speed_names_the_middle_the_slow_tenth_and_the_slowest(self) -> None:
        self.assertIsNone(samples.speed([]))
        self.assertEqual({"timed": 1, "half": 7, "nine_in_ten": 7, "slowest": 7}, samples.speed([7]))
        self.assertEqual({"timed": 20, "half": 11, "nine_in_ten": 19, "slowest": 20}, samples.speed(range(1, 21)))


class DidItHelpRouteTests(AppTestCase):
    def test_the_page_gets_the_samples_and_the_speed_and_no_activity_counts(self) -> None:
        status, body, _ = self.request("GET", "/api/did-it-help")
        self.assertEqual((200, [], []), (status, body["samples"], body["unreadable"]))
        self.assertEqual({"days": 7, "searches": None, "briefings": None}, body["speed"])
        path = self.root / "results.json"
        path.write_text(json.dumps(GOOD), encoding="utf-8")
        samples.add(path)
        now = api_now()
        store = Store.open(database_path())
        try:
            for at, kind, taken in ((now, "recall", 300), (now, "recall", 500), (now, "briefing", 600),
                                    ("2026-01-01T00:00:00Z", "briefing", 9000)):
                store.add_event(at=at, kind=kind, summary="x", details={"ms": taken})
        finally:
            store.close()
        body = self.request("GET", "/api/did-it-help")[1]
        self.assertEqual({"samples", "unreadable", "speed"}, set(body))
        self.assertEqual(GOOD["agents"], body["samples"][0]["agents"])
        self.assertEqual(500, body["speed"]["searches"]["slowest"])
        self.assertEqual({"timed": 1, "half": 600, "nine_in_ten": 600, "slowest": 600}, body["speed"]["briefings"])


def api_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


if __name__ == "__main__":
    unittest.main()
