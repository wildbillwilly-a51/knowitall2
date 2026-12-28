from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from knowitall2.learning import share as shares

NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)


def answer(name: str, *, hours: float = 1, model: str = "claude-opus-5-6", output: int = 50_000, **usage) -> str:
    """One log line of an answer; 50,000 tokens of Opus 5.6 output cost one dollar."""

    at = (NOW - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
    return json.dumps({"type": "assistant", "timestamp": at, "requestId": f"req-{name}", "message": {
        "id": f"msg-{name}", "model": model, "usage": {"output_tokens": output, **usage}}}) + "\n"


class ShareTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "home"
        self.logs = Path(folder.name) / "projects"
        self.chat = self.logs / "work" / "chat.jsonl"
        self.chat.parent.mkdir(parents=True)
        patch = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, path: Path, *lines: str, more: bool = False) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a" if more else "w", encoding="utf-8", newline="\n") as stream:
            stream.writelines(lines)
        os.utime(path, (NOW.timestamp(), NOW.timestamp()))

    def calls(self, *calls: tuple[str | None, float, float]) -> None:
        """KnowItAll2's own calls: purpose, cost, hours ago."""

        lines = []
        for number, (purpose, cost, hours) in enumerate(calls):
            at = (NOW - timedelta(hours=hours)).isoformat()
            lines.append({"event": "start", "id": f"a-{number}", "at": at, "purpose": purpose})
            lines.append({"event": "end", "id": f"a-{number}", "at": at, "outcome": "ok", "usage": {"cost_usd": cost}})
        file = self.home / "learner" / "backend-attempts.jsonl"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

    def spent(self) -> float:
        return round(sum(cost for _, cost in shares.Reader().read(self.logs, now=NOW)), 6)

    def test_the_share_of_each_week(self) -> None:
        self.write(self.chat, answer("now", output=300_000), answer("before", hours=24 * 10, output=450_000))
        self.calls(("transcript-quick", 1.0, 2), ("transcript-final", 1.0, 3), (None, 2.0, 4),
                   ("transcript-final", 1.0, 24 * 9))
        found = shares.share(root=self.logs, now=NOW)
        self.assertEqual({"learning": 20.0, "other": 20.0, "chats": 60.0}, found["week"])
        self.assertEqual({"learning": 10.0, "other": 0.0, "chats": 90.0}, found["before"])

    def test_odd_lines_in_the_call_ledger_do_not_hide_the_share(self) -> None:
        self.write(self.chat, answer("a"))
        self.calls(("transcript-quick", 1.0, 2))
        at = (NOW - timedelta(hours=1)).isoformat()
        with (self.home / "learner" / "backend-attempts.jsonl").open("a", encoding="utf-8") as stream:
            for line in ([], {"event": "end", "id": ["x"], "at": at, "usage": 5}, {"event": "start", "id": ["x"], "at": at}):
                stream.write(json.dumps(line) + "\n")
        self.assertEqual(50.0, shares.share(root=self.logs, now=NOW)["week"]["learning"])

    def test_no_share_without_chats_to_compare_with(self) -> None:
        self.calls(("transcript-quick", 1.0, 2))
        self.assertEqual({"week": None, "before": None}, shares.share(root=self.logs, now=NOW))

    def test_an_answer_counts_once_however_often_it_is_written(self) -> None:
        # One line per part of an answer, its usage growing; and again in a chat continued from this one.
        self.write(self.chat, answer("a", output=10_000), answer("a", output=50_000))
        self.write(self.logs / "work" / "continued.jsonl", answer("a", output=50_000))
        self.assertEqual(1.0, self.spent())

    def test_helper_agents_count(self) -> None:
        self.write(self.logs / "work" / "chat" / "subagents" / "agent-1.jsonl", answer("helper"))
        self.assertEqual(1.0, self.spent())

    def test_only_new_lines_are_read_and_a_half_written_one_waits(self) -> None:
        whole = answer("b")
        self.write(self.chat, answer("a"), whole[:40])
        self.assertEqual(1.0, self.spent())
        self.write(self.chat, whole[40:], more=True)
        with mock.patch.object(shares, "_answer", wraps=shares._answer) as parsed:
            self.assertEqual(2.0, self.spent())
            self.assertEqual(1, parsed.call_count)
            self.assertEqual(2.0, self.spent())
            self.assertEqual(1, parsed.call_count)   # nothing new: nothing read

    def test_a_log_written_anew_is_read_again(self) -> None:
        self.write(self.chat, answer("a"), answer("b"))
        self.assertEqual(2.0, self.spent())
        self.write(self.chat, answer("c"))
        self.assertEqual(3.0, self.spent())   # what was used stays used

    def test_odd_lines_are_passed_over(self) -> None:
        self.write(self.chat, "not json \"usage\" \"assistant\"\n", '{"type": "assistant", "message": "usage"}\n',
                   json.dumps({"type": "assistant", "timestamp": "soon", "message": {
                       "id": "m", "usage": {"output_tokens": 5}}}) + "\n",
                   answer("made-up", model="<synthetic>"), answer("a"))
        self.assertEqual(1.0, self.spent())

    def test_a_damaged_file_is_made_again(self) -> None:
        self.write(self.chat, answer("a"))
        file = self.home / "learner" / "usage-share.db"
        file.parent.mkdir(parents=True)
        file.write_bytes(b"not a database, but long enough to be taken for one" * 40)
        self.assertEqual(1.0, self.spent())

    def test_prices(self) -> None:
        million = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000,
                   "cache_creation_input_tokens": 2_000_000, "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}
        self.assertAlmostEqual(4 + 20 + 0.2 + 5 + 8, shares.cost("claude-opus-5-6", million))
        self.assertAlmostEqual(5 + 25 + 0.5 + 6.25 + 10, shares.cost("claude-opus-5", million))
        self.assertAlmostEqual(2 + 10 + 0.1 + 2.5 + 4, shares.cost("claude-sonnet-5-6", million))
        self.assertAlmostEqual(8 + 40 + 0.2 + 10 + 16, shares.cost("claude-fable-5-2", million))
        # A model not listed yet counts at its family's current price.
        self.assertEqual(shares.cost("claude-sonnet-5-6", million), shares.cost("claude-sonnet-9", million))


if __name__ == "__main__":
    unittest.main()
