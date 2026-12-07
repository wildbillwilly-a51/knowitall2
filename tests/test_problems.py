import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from knowitall2 import journal, problems

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def entry(at: str, source: str, message: str) -> dict:
    return {"at": at, "source": source, "message": message, "details": {}}


class KindTests(unittest.TestCase):
    def kind(self, source: str, message: str) -> str:
        return problems.kind_of({"source": source, "message": message}).key

    def test_the_log_entries_seen_on_a_real_computer_get_plain_kinds(self) -> None:
        cases = {
            ("learning", "learning stopped: claude-cli paused until 2026-11-06T22:34:21+00:00: the Claude CLI "
                         "reported: You've hit your weekly limit"): "usage-limit",
            ("learning", "a learning call failed for session ee15: the Claude CLI reported: You've hit your 5-hour "
                         "limit - resets 3am"): "usage-limit",
            ("learning", "learning stopped: claude-cli paused until 2026-10-19T04:49:24+00:00: Operator pause"):
                "paused",
            ("learning", "no Claude Code engine was found, so nothing can be learned yet."): "no-engine",
            ("message hook (codex)", "what it records was not kept: OperationalError: database is locked"):
                "database-busy",
            ("maintenance", "a review call failed for project alpha: the maintenance answer has invalid review "
                            "target IDs"): "review-answer",
            ("maintenance", "Maintenance is falling behind. The queue grew."): "falling-behind",
            ("maintenance", "6 change(s) tidying up made were not confirmed on the server before its turn ended"):
                "unconfirmed",
            ("learning", "a final pass failed for session 21c7: the final pass left memories unreviewed"):
                "chat-unfinished",
            ("learning", "learning stopped: transcript aliases have independent progress"): "history-stuck",
            ("update", "git fetch failed: Git found no version to update to"): "update-nothing",
            ("session-start hook (codex)", "its output could not be written: [Errno 22] Invalid argument"):
                "agent-help",
            ("sync", "a row from the server was set aside"): "sharing",
            ("knowledge files", "a refresh failed"): "knowledge-files",
            ("something new", "it broke"): "other",
        }
        for (source, message), expected in cases.items():
            with self.subTest(source=source, message=message):
                self.assertEqual(expected, self.kind(source, message))

    def test_a_kind_does_not_claim_another_parts_entries(self) -> None:
        # A hook's "database is locked" is busy, but a sync's word "limit" is not a learning usage limit.
        self.assertEqual("sharing", self.kind("sync", "the server said: rate limit exceeded"))


class GroupTests(unittest.TestCase):
    def test_repeats_fold_into_one_group_with_counts_times_and_the_latest_examples(self) -> None:
        entries = [entry(f"2026-12-0{day}T10:00:00Z", "maintenance", f"a review call failed for project p{day}: "
                         "the maintenance answer has invalid review target IDs") for day in range(7, 0, -1)]
        [group] = problems.groups(entries, now=NOW)
        self.assertEqual(("review-answer", "unexpected", 7), (group["kind"], group["severity"], group["count"]))
        self.assertEqual(("2026-12-01T10:00:00Z", "2026-12-07T10:00:00Z"), (group["first_at"], group["last_at"]))
        self.assertTrue(group["recent"])
        self.assertEqual(problems.EXAMPLES_KEPT, len(group["examples"]))
        self.assertIn("p7", group["examples"][0]["message"])

    def test_what_happened_lately_comes_first_and_old_needs_you_is_history(self) -> None:
        entries = [
            entry("2026-12-07T11:00:00Z", "learning", "learning stopped: You've hit your weekly limit"),
            entry("2026-12-05T11:00:00Z", "learning", "no Claude Code engine was found"),
            entry("2026-12-01T11:00:00Z", "app", "the app server failed on a request"),
        ]
        grouped = problems.groups(entries, now=NOW)
        self.assertEqual(["usage-limit", "no-engine", "app"], [group["kind"] for group in grouped])
        self.assertEqual([True, False, False], [group["recent"] for group in grouped])
        entries.append(entry("2026-12-07T09:00:00Z", "learning", "no Claude Code engine was found"))
        self.assertEqual(["no-engine", "usage-limit", "app"], [group["kind"] for group in problems.groups(entries, now=NOW)])


class ClearTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        self.environment.start()
        journal._last_problem.clear()

    def tearDown(self) -> None:
        self.environment.stop()
        self.temporary.cleanup()

    def write(self, at: str, message: str) -> None:
        path = journal.problems_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry(at, "learning", message)) + "\n")

    def test_clearing_hides_what_came_before_and_keeps_the_log(self) -> None:
        self.write("2026-12-05T10:00:00Z", "learning stopped: You've hit your weekly limit")
        self.write("2026-12-06T10:00:00Z", "a final pass failed for session s1")
        self.assertEqual(2, problems.read(now=NOW)["total"])
        problems.clear(now="2026-12-06T12:00:00Z")
        self.write("2026-12-07T10:00:00Z", "a final pass failed for session s2")
        shown = problems.read(now=NOW)
        self.assertEqual((1, 2, "2026-12-06T12:00:00Z"), (shown["total"], shown["hidden"], shown["cleared_at"]))
        self.assertEqual(["chat-unfinished"], [group["kind"] for group in shown["groups"]])
        everything = problems.read(include_cleared=True, now=NOW)
        self.assertEqual((3, 0), (everything["total"], everything["hidden"]))
        self.assertEqual(3, len(journal.read_problems()))

    def test_a_damaged_clear_mark_counts_as_never_cleared(self) -> None:
        self.write("2026-12-05T10:00:00Z", "a final pass failed")
        problems.cleared_path().write_text("not json", encoding="utf-8")
        self.assertIsNone(problems.read(now=NOW)["cleared_at"])
        self.assertEqual(1, problems.read(now=NOW)["total"])


if __name__ == "__main__":
    unittest.main()
