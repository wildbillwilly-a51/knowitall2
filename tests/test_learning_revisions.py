"""Synthetic session replay through quick publication, native review and storage."""
import dataclasses
import tempfile
import unittest
from pathlib import Path

from _support import make_repository
from test_learning import FakeEngine, review
from knowitall2.learning.dossier import build_dossiers
from knowitall2.learning.learner import publish_with_ids
from knowitall2.learning.settle import settle
from knowitall2.learning.transcripts import Event, Session
from knowitall2.memory import Memory
from knowitall2.store import Store


class RevisionTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = make_repository(Path(root.name) / "atlas", "https://git.example.org/lab/atlas.git")
        self.store = Store.in_memory()
        self.addCleanup(self.store.close)
        self.memory = Memory(self.store, agent="learner")
        self.session = Session("codex", "synthetic", self.path / "session.jsonl", cwd=str(self.path))

    def turn(self, text, *, kind="user", at="2026-08-01T02:00:00Z"):
        start = len(self.session.events) * 1000
        self.session.events.append(Event(kind, text, start=start, end=start + 1000, at=at))
        return build_dossiers(dataclasses.replace(self.session, events=self.session.events[-1:]), require_user=False)[0]

    def seed(self, text, **options):
        return self.memory.remember(text, source="user", project_path=self.path, scope="project",
                                    recorded_at="2026-07-01T10:30:00Z", **options).record

    def quick(self, part, text, kind="fact", evidence=None):
        candidate = dict(text=text, evidence=evidence or part.user_texts[-1], kind=kind,
                         subjects=["Atlas"], scope="project", project="atlas")
        result, ids = publish_with_ids(self.memory, candidate, part, provisional=True)
        self.assertEqual("saved", result)
        return self.store.get(ids[0])

    def finish(self, *reviews, parts=None, **kwargs):
        parts = parts or build_dossiers(self.session, require_user=False)
        engine = FakeEngine(finals=[dict(reviews=list(reviews), memories=[]) for _ in parts])
        return settle(self.memory, engine, parts, session=self.session, run="test", **kwargs)

    def test_dated_field_replacement_preserves_history_and_the_rest_of_the_statement(self):
        original = "Atlas preview uses port 7021 on loopback only. Keep 9 recovery copies."
        old = self.seed(original)
        self.turn("The final Atlas preview port is 7023.", at="2026-08-01T01:00:00Z")
        self.turn("Correction. The final Atlas preview port is 7028. Keep all other settings.")
        self.finish()
        self.assertEqual("superseded", self.store.get(old.id).status)
        self.assertEqual(original, self.store.get(old.id).text)
        answer = self.memory.recall(old.id, project_path=self.path)
        self.assertIn(original.replace("7021", "7028"), answer)
        self.assertNotIn("7021", self.memory.recall("preview port", project_path=self.path))
        self.assertNotIn("7023", self.memory.briefing(project_path=self.path))

    def test_a_status_retirement_cannot_undo_an_explicit_version_change(self):
        original = "Atlas testing uses v5. Production is on v3 and requires two signatures."
        old = self.seed(original)
        part = self.turn("Check both versions and preview production without applying changes.",
                         at="2026-08-01T01:00:00Z")
        row = self.quick(part, original.replace("v5", "v6"))
        self.assertEqual("active", self.store.get(old.id).status)
        self.turn("Testing stays v6. Production stays v3.")
        self.finish(review("p1", "retire", retire_reason="status"))
        self.assertEqual(row.id, self.store.get(old.id).superseded_by)
        self.assertEqual("active", self.store.get(row.id).status)
        self.assertEqual("user_stated", self.store.get(row.id).verification)
        self.assertEqual([], self.store.tagged_active("provisional"))
        self.assertIn("Production is on v3", self.memory.recall("testing", project_path=self.path))

    def test_earlier_quoted_temporary_unverified_and_partial_turns_cannot_change_a_user_value(self):
        row = self.seed("Atlas testing uses v5. Production is on v3.")
        for message, options in [('Testing stays v6.', {'at': '2025-01-01T01:00:00Z'}),
                                 ('Testing stays v6.', {'kind': 'agent_report'}),
                                 ('Testing stays v6.', {'kind': 'assistant'}),
                                 ('Testing stays v6.', {'at': None}),
                                 ('Testing stays v6. Only for this test.', {}),
                                 ('Testing stays v6. Except in production.', {}),
                                 ('For this demo only. Testing stays v6.', {}),
                                 ('Testing stays v6 for now.', {}), ('"Testing stays v6."', {}),
                                 ('Testing stays v6. Testing stays v7.', {}), ('Testing stays v6?', {}),
                                 ('Production stays v6.', {}), ('Testing stays v6. Scratch that.', {})]:
            self.turn(message, **options)
            self.finish()
            self.assertEqual("active", self.store.get(row.id).status, message)
        self.turn("Testing stays v7.")
        self.finish(partial=True)
        self.assertEqual("active", self.store.get(row.id).status)

    def test_short_limit_and_late_correction_in_different_parts(self):
        first = self.turn("For Atlas delivery packets use /data/out. Limit packets to 12 files.",
                          at="2026-08-01T01:00:00Z")
        old = self.quick(first, "Limit packets to 12 files.", "preference", "Limit packets to 12 files.")
        last = self.turn("Correct the Atlas delivery limit to 24 files instead of 12.")
        self.finish(review("p1", "correct", text="Limit Atlas delivery packets to 24 files.",
                           kind="decision", evidence=last.user_texts[0], disputed="12"), parts=[first, last])
        answer = self.memory.recall("packets", project_path=self.path)
        self.assertIn("24 files", answer)
        self.assertNotIn("12 files", answer)
        self.assertEqual("superseded", self.store.get(old.id).status)
        self.assertEqual([], self.store.tagged_active("provisional"))

    def test_corrected_sibling_does_not_leave_the_shorter_obsolete_copy(self):
        before = "Atlas snapshots stay in /opt/atlas/snap. Keep 4 generations."
        self.seed(before)
        first = self.turn("Audit snapshots before pruning and keep the usual count.", at="2026-08-01T01:00:00Z")
        short = before + " Audit snapshots before pruning."
        long = short + " `atlas prune --dry-run` previews pruning without deleting anything."
        self.quick(first, short, "procedure")
        self.quick(first, long, "procedure")
        final = self.turn("Correction to the snapshot policy, retain 9 generations now.")
        self.finish(review("p1", "retire", retire_reason="repeat", repeat_of="p2"),
                    review("p2", "correct", text=long.replace("4", "9"), evidence=final.user_texts[0],
                           disputed="Keep 4 generations."))
        answer = self.memory.recall("snapshot generations", project_path=self.path)
        self.assertNotIn("4 generations", answer)
        self.assertIn("9 generations", answer)
        self.assertIn("--dry-run", answer)

    def test_reviewed_diagnosis_and_recovery_share_a_search_result(self):
        part = self.turn("The archive index is stale. Rebuild the index and retry the export.")
        procedure = ('For Atlas export failures reporting "ERROR: stale archive index", '
                     'run `atlas refresh` to rebuild the index and rerun `atlas export`.')
        lesson = ("In Atlas a stale archive index causes `atlas export` to fail. "
                  "Rebuilding the index with `atlas refresh` resolves the failure.")
        first = self.quick(part, procedure, "procedure")
        second = self.quick(part, lesson, "lesson")
        self.finish(review("p1", "confirm"), review("p2", "retire", retire_reason="repeat", repeat_of="p1"))
        successor = self.store.get(first.id).superseded_by
        self.assertIsNotNone(successor)
        self.assertEqual(successor, self.store.get(second.id).superseded_by)
        self.assertEqual("unverified", self.store.get(successor).verification)
        answer = self.memory.recall("stale archive index", project_path=self.path)
        self.assertIn("resolves the failure", answer)
        self.assertIn("rerun `atlas export`", answer)
        self.assertIn("1 memory", answer)

    def test_late_exception_warns_on_a_lossy_correction_without_reopening_the_quick_record(self):
        original = "For Atlas manifests run atlas render then atlas lint. Do not publish when lint fails."
        first = self.turn(original, at="2026-08-01T01:00:00Z")
        row = self.quick(first, original.replace("manifests", "release manifests"), "procedure")
        last = self.turn("Only documentation previews may skip lint. All other manifests require it.")
        self.finish(review("p1", "correct", text="For Atlas manifests run atlas render then atlas lint. "
                           "Only documentation previews may skip lint. Never publish if lint fails.",
                           evidence=last.user_texts[0], disputed="run atlas render then atlas lint"))
        self.assertEqual([], self.store.tagged_active("provisional"))
        self.assertIn("disputed", self.store.get(row.id).tags)
        self.assertIn("unresolved conflict", self.memory.recall("manifests", project_path=self.path))

    def test_confirmed_procedure_keeps_the_exclusive_exception(self):
        words = "Verify all releases before sending. Only local rehearsals are exempt from verification."
        part = self.turn(words)
        record = self.quick(part, "Verify all releases before sending. Local rehearsals are exempt.", "procedure")
        self.finish(review("p1", "confirm"))
        self.assertEqual(words, self.store.get(record.id).text)
        self.assertIn("Only local rehearsals", self.memory.recall("rehearsals", project_path=self.path))
