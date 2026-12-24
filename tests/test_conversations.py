"""Offline history pilot. Only synthetic sessions and temporary project stores."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _support  # noqa: F401
from test_codex_store import NAME, PACKED, PLAIN
from knowitall2.conversations import Entry, LocalHistory, Source
from knowitall2.learning import codex_store


MEMORY = "k-0123456789"
FIRST = Source("claude-code", "one", "one.jsonl")
OTHER = Source("codex", "two", "two.jsonl")
QUESTION = Entry("5:0", "user", "Keep the build status")
REPLY = Entry("7:0", "assistant", "Check both tags")


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.history = self.open_project("a")

    def open_project(self, project):
        history = LocalHistory(project, self.folder)
        self.addCleanup(history.close)
        return history

    def test_consent_exclusion_and_stale_writers(self):
        h = self.history
        self.assertIsNone(h.capture(FIRST, [QUESTION]))
        self.assertIsNone(h.capture_log(self.folder / "no log"))
        self.assertFalse(h.search("build"))
        h.capture(FIRST, [QUESTION], consent=True)
        stale = self.open_project("a")
        h.capture(FIRST, [QUESTION, Entry("8:0", "user", "Don't record this conversation.")], consent=True)
        self.assertIsNone(stale.capture(FIRST, [QUESTION], consent=True))
        self.assertIsNone(h.capture(Source("claude-code", "one", "resumed"), [QUESTION], consent=True))
        self.assertEqual([], h.search("build"))

    def test_append_across_reopen_and_project_scope(self):
        h = self.history
        h.capture(FIRST, [QUESTION], consent=True)
        before = h.search("BUILD")[0]
        self.assertFalse(self.open_project("b").search("build"))
        reopened = self.open_project("a")
        reopened.capture(FIRST, [QUESTION, REPLY], consent=True)
        reopened.capture(FIRST, [QUESTION, REPLY], consent=True)
        self.assertEqual([before], reopened.search("build"))
        self.assertEqual([QUESTION.text, REPLY.text], [e["body"] for e in reopened.context(before["id"])])
        self.assertEqual([], reopened.search("%"))
        with self.assertRaises(ValueError):
            reopened.capture(FIRST, [REPLY, QUESTION], consent=True)
        with self.assertRaises(ValueError):
            reopened.capture(FIRST, [QUESTION], consent=True)
        self.assertEqual([before], reopened.search("build"))

    def test_failed_batch_is_atomic_and_never_persists_secrets(self):
        h = self.history
        h.capture(FIRST, [QUESTION], consent=True)
        with self.assertRaises(ValueError):
            h.capture(FIRST, [QUESTION, REPLY, Entry("9:0", "thinking", "private")], consent=True)
        self.assertFalse(h.search("tags"))
        token = "ghp_" + "x" * 36
        h.capture(FIRST, [QUESTION, Entry("9:0", "assistant", "value " + token),
                          Entry("10:0", "user", "<pasted_content>discard</pasted_content>")], consent=True)
        self.assertTrue(h.search("redacted"))
        self.assertFalse(h.search("discard"))
        self.assertNotIn(token.encode(), next(self.folder.glob("*.sqlite")).read_bytes())

    def test_keep_knowledge_marks_deleted_and_cannot_restore_chat(self):
        h = self.history
        h.capture(FIRST, [QUESTION], consent=True)
        anchor = FIRST.anchor(QUESTION.point)
        h.link(MEMORY, anchor, "supports")
        self.assertEqual([], h.delete(FIRST, with_knowledge=False))
        self.assertIsNone(h.sources(MEMORY)[0]["id"])
        self.assertEqual(1, h.sources(MEMORY)[0]["source_deleted"])
        self.assertEqual([], h.context(anchor))
        with self.assertRaises(sqlite3.IntegrityError):
            h.link(MEMORY, anchor, "supports")
        self.assertIsNone(h.capture(FIRST, [QUESTION], consent=True))

    def test_independent_support_survives_but_mentions_do_not_count(self):
        h = self.history
        orphan = "k-aaaaaaaaaa"
        for source in [FIRST, OTHER]:
            h.capture(source, [QUESTION], consent=True)
            h.link(MEMORY, source.anchor(QUESTION.point), "supports")
            h.link(orphan, source.anchor(QUESTION.point), "mentions" if source == OTHER else "supports")
        self.assertEqual([orphan], h.delete(FIRST, with_knowledge=True))
        self.assertEqual([], h.sources(orphan))
        self.assertEqual([OTHER.chat], [r["chat"] for r in h.sources(MEMORY)])
        self.assertEqual([MEMORY], h.delete(OTHER, with_knowledge=True))

    def test_claude_capture_filters_and_attributes_only_paired_receipt(self):
        log = self.folder / FIRST.branch
        use = {"type": "tool_use", "id": "a", "name": "mcp__knowitall2__remember", "input": {"text": "hidden"}}
        receipt = {"type": "tool_result", "tool_use_id": "a", "content": f"Saved [{MEMORY}] (hidden)"}
        rows = [
            ("user", "Review the choice"), ("assistant", [{"type": "thinking", "text": "hidden"}, use]),
            ("user", [dict(receipt, tool_use_id="wrong"), receipt]),
            ("assistant", [{"type": "text", "text": "shelved"}])]
        log.write_bytes(b"".join(json.dumps(dict(type=role, sessionId="one", message=dict(content=content))).encode()
                                 + b"\n" for role, content in rows))
        h = self.history
        self.assertEqual(FIRST.chat, h.capture_log(log, consent=True))
        self.assertFalse(h.search("hidden"))
        self.assertEqual(["saved"], [r["relation"] for r in h.sources(MEMORY)])
        self.assertTrue(h.search("shelved"))
        with log.open("ab") as stream:
            stream.write(json.dumps(dict(type="assistant", sessionId="one", message=dict(
                content=[dict(use, name="mcp__knowitall2__sources")]))).encode() + b"\n")
        self.assertIsNone(h.capture_log(log, consent=True))
        self.assertFalse(h.search("shelved"))

    def test_codex_receipt_does_not_become_evidence(self):
        path = self.folder / NAME
        def completed(item):
            return {"type": "event_msg", "payload": {"type": "item_completed", "item": item}}
        receipt = {"type": "McpToolCall", "server": "knowitall2", "tool": "remember",
                   "result": {"content": [{"type": "text", "text": f"Saved [{MEMORY}] (hidden)"}]}}
        rows = [{"type": "session_meta", "payload": {"id": "two", "source": "vscode"}},
                completed({"type": "UserMessage", "content": "try this"}), completed(receipt)]
        path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
        h = self.history
        h.capture_log(path, consent=True)
        self.assertEqual("saved", h.sources(MEMORY)[0]["relation"])
        with self.assertRaises(ValueError):
            h.link(MEMORY, h.sources(MEMORY)[0]["id"], "supports")
        self.assertIsNone(h.locate(Source("codex", "two", NAME), MEMORY, (0, 0), (9999, 0)))
        self.assertFalse(h.search("hidden"))

    def test_repeated_quotes_require_exact_window(self):
        h = self.history
        h.capture(FIRST, [QUESTION, REPLY, Entry("99:1", "assistant", REPLY.text)], consent=True)
        self.assertIsNone(h.locate(FIRST, REPLY.text, (0, 0), (100, 0)))
        self.assertEqual(FIRST.anchor(REPLY.point), h.locate(FIRST, REPLY.text, (7, 0), (99, 1)))
        self.assertIsNone(h.locate(FIRST, REPLY.text, (7, 1), (99, 1)))

    def test_omitted_passage_is_not_independent_support(self):
        h = self.history
        h.capture(FIRST, [Entry("1:0", "user", "[passage withheld]")], consent=True)
        with self.assertRaises(ValueError):
            h.link(MEMORY, FIRST.anchor("1:0"), "supports")
        self.assertEqual([], h.sources(MEMORY))

    def test_codex_compression_and_archive_move_preserve_anchors(self):
        path = self.folder / "sessions/2026/10/20" / NAME
        path.parent.mkdir(parents=True)
        path.write_bytes(PLAIN)
        h = self.history
        chat = h.capture_log(path, consent=True)
        before = h.search("NAS")
        self.assertTrue(before)
        packed = self.folder / "archived_sessions" / (NAME + ".zst")
        packed.parent.mkdir()
        packed.write_bytes(PACKED)
        path.unlink()
        with patch.object(codex_store, "read_bytes", return_value=PLAIN):
            self.assertEqual(chat, h.capture_log(packed, consent=True))
        self.assertEqual(before, h.search("NAS"))
