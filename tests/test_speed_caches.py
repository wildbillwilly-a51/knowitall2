"""The answers the app and the learner remember to stay fast stay the same answers (2026-12-05)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from knowitall2 import catalog, journal
from knowitall2.learning import log_identity
from knowitall2.memory import Memory
from knowitall2.store import Store


class PathKeyTests(unittest.TestCase):
    def test_an_absolute_spelling_is_remembered_and_a_relative_one_is_not(self) -> None:
        absolute = str(Path(tempfile.gettempdir()).resolve() / "chats" / "one.jsonl")
        log_identity._KEYS.pop(absolute, None)
        first = log_identity.path_key(absolute)
        self.assertEqual(first, log_identity._KEYS[absolute])
        self.assertEqual(first, log_identity.path_key(Path(absolute)))
        self.assertEqual(first, log_identity._path_key(absolute))
        relative = os.path.join("chats", "two.jsonl")
        log_identity.path_key(relative)
        self.assertNotIn(relative, log_identity._KEYS)   # it depends on the working folder

    def test_windows_spellings_still_meet(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows spellings")
        plain = "C:\\Users\\Someone\\.claude\\projects\\a\\b.jsonl"
        self.assertEqual(log_identity.path_key(plain), log_identity.path_key("\\\\?\\" + plain))
        self.assertEqual(log_identity.path_key(plain), log_identity.path_key(plain.upper()))
        self.assertNotIn("\\Users\\Someone\\x.jsonl", log_identity._KEYS)   # no drive: never remembered
        relative = "\\\\?\\C:chats\\x.jsonl"   # drive-relative once its prefix is gone
        log_identity.path_key(relative)
        self.assertNotIn(relative, log_identity._KEYS)


class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.store = Store.open(Path(self.temporary.name) / "memory.db")
        self.memory = Memory(self.store, agent="codex", record_events=True)

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()


class CandidateOriginTests(StoreTestCase):
    def test_an_origin_is_found_once_and_none_found_is_asked_again_later(self) -> None:
        record = self.memory.remember("The NAS is nas01.", detect_project=False).record
        self.assertEqual((None, None), self.store.candidate_origin(record.id))
        journal.record(self.store, "candidate", record.text, outcome="saved", agent="claude-code",
                       record_ids=[record.id])
        self.assertEqual((None, None), self.store.candidate_origin(record.id))   # "none" is kept a while
        with mock.patch("knowitall2.store._NO_ORIGIN_SECONDS", 0):
            self.assertEqual(("claude-code", None), self.store.candidate_origin(record.id))
        with mock.patch.object(Store, "_candidate_origin", side_effect=AssertionError("asked again")):
            self.assertEqual(("claude-code", None), self.store.candidate_origin(record.id))
        with mock.patch("knowitall2.store._ORIGIN_SECONDS", 0), \
                mock.patch.object(Store, "_candidate_origin", return_value=("codex", "renamed")):
            self.assertEqual(("codex", "renamed"), self.store.candidate_origin(record.id))   # found ones expire too


class CatalogOverviewTests(StoreTestCase):
    def test_the_overview_read_at_once_matches_each_system_read_alone(self) -> None:
        now = "2026-12-05T12:00:00Z"
        nas = catalog.system_id_for("NAS")
        router = catalog.system_id_for("router")
        self.store.upsert_system(system_id=nas, name="NAS", area="Storage and backups", kind="service",
                                 aliases=["nas01"], now=now)
        self.store.upsert_system(system_id=router, name="router", area="Networking", kind="service", aliases=[],
                                 now=now)
        for text, system, facet in (("The NAS is nas01.", nas, "where"), ("The NAS sign-in is in the vault.", nas,
                                    "signin"), ("The router is at 10.0.0.1.", router, "where"),
                                    ("Backups of nas01 run nightly.", router, "other"), ("A general note.", None,
                                                                                        "other")):
            record = self.memory.remember(text, detect_project=False).record
            self.store.set_note(record.id, headline=text, system_id=system, facet=facet, written_by="catalog", now=now)
        shown = catalog.overview(self.store)
        cards = {card["id"]: card for area in shown["areas"] for card in area["systems"]}
        for system in self.store.systems_list():
            alone = catalog.profile(self.store, system)
            self.assertEqual((alone["memories"], alone["status"], len(alone["missing"]) + len(alone["gaps"])),
                             (cards[system["id"]]["memories"], cards[system["id"]]["status"],
                              cards[system["id"]]["missing"]))
        self.assertEqual(1, shown["general"])
        # The router's memory naming nas01 counts for the NAS too, read at once or alone.
        self.assertEqual(["Backups of nas01 run nightly."],
                         [item["text"] for item in catalog.profile(self.store, self.store.system(nas))["elsewhere"]])


if __name__ == "__main__":
    unittest.main()
