import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from _support import Clock, make_repository

from knowitall2 import review
from knowitall2.cli import main
from knowitall2.learning import moments
from knowitall2.learning.extractor import ClaudeCliExtractor, ExtractionError
from knowitall2.learning.maintenance import (
    REVIEW_PROMPT,
    ClaudeCliReviewer,
    build_groups,
    cluster,
    maintain,
    plan,
    render_group,
)
from knowitall2.learning.state import LearnerState, RunLock
from knowitall2.learning.maintenance import ReviewResult
from knowitall2.memory import Memory, MemoryInputError
from knowitall2.store import Store


class FakeReviewer:
    def __init__(self, results) -> None:
        self.results = list(results)
        self.texts = []

    def review(self, text):
        self.texts.append(text)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class MaintenanceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.project = make_repository(self.root / "alpha", "https://gitlab.example.com/team/alpha.git")
        self.store = Store.in_memory()
        self.clock = Clock("2026-09-27T12:00:00Z")
        self.memory = Memory(self.store, agent="maintenance", clock=self.clock)
        self.state = LearnerState(self.root / "state.json")

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()

    def save(self, text: str, **options):
        return self.memory.remember(text, project_path=self.project, **options).record

    def run_maintenance(self, reviewer, *, budget: int = 10):
        return maintain(memory=self.memory, reviewer=reviewer, state=self.state, budget=budget, dry_run=False)

    def status(self, record_id: str) -> str:
        return self.store.get(record_id).status


class CapacityTests(MaintenanceTestCase):
    def test_observation_keeps_waiting_distinct_and_counts_versions_seen_only_once(self) -> None:
        from knowitall2.learning.maintenance import Group, MaintenanceReport, member_key

        ready = self.save("AsterRecorder has a newly requested check.")
        waiting = self.save("AsterRecorder has a second recorded detail.")
        request_at = "2026-09-28T12:00:00Z"
        report = MaintenanceReport(plan=[
            (Group("global", "ready", [ready], review_class="requested", requested_dates={ready.id: request_at}),
             "review"),
            (Group("global", "waiting", [waiting], oldest_unreviewed_record=waiting.updated_at, review_class="first"),
             "waiting"),
        ])
        report.observe(self.state, request_at)
        self.assertIsNone(report.observed_intake)
        self.assertEqual(1, report.queue_details()["ready_versions"])
        self.assertEqual(1, report.queue_details()["waiting_versions"])
        self.assertEqual(request_at, report.queue_details()["oldest_ready_record"])
        added = self.save("AsterRecorder exports on a separate data port.")
        report.plan[1][0].members.append(added)
        report.completed_versions.add(member_key(added))
        report.observe(self.state, "2026-09-28T13:00:00Z")
        self.assertEqual(1, report.observed_intake)
        self.assertEqual(request_at, report.observed_since)
        self.assertNotIn(member_key(added), self.state.maintenance_observation["versions"])

    def test_reserve_does_not_sample_previously_reviewed_records(self) -> None:
        from knowitall2.learning.state import MAINTENANCE_RESERVE

        self.save("AsterRecorder sends events to the recording service.")
        self.save("AsterRecorder stores files in its archive folder.")
        self.assertGreater(self.run_maintenance(FakeReviewer([[]])).calls, 0)
        self.clock.value = "2026-11-27T12:00:00Z"
        no_calls = FakeReviewer([])
        result = maintain(memory=self.memory, reviewer=no_calls, state=self.state, budget=4,
                          dry_run=False, origin=MAINTENANCE_RESERVE)
        self.assertGreater(result.queue_details()["periodic_versions"], 0)
        self.assertEqual(0, result.calls)
        self.assertFalse(no_calls.texts)

    def test_released_hold_is_not_new_intake_and_starts_its_ready_wait_at_release(self) -> None:
        from knowitall2.learning.maintenance import Group, MaintenanceReport, pressure_issues

        row = self.save("AsterRecorder has a newly released review.")
        group = Group("global", "request", [row], review_class="requested")
        first = MaintenanceReport(plan=[(group, "held")])
        first.observe(self.state, "2026-10-01T10:00:00Z")
        released = MaintenanceReport(plan=[(group, "review")])
        released.observe(self.state, "2026-10-10T10:00:00Z")
        self.assertEqual(0, released.observed_intake)
        self.assertEqual("2026-10-10T10:00:00Z", released.oldest_observed_ready)
        trend = {"growing_at_cap": False}
        self.assertEqual([], pressure_issues(released.queue_details(), trend,
                                             datetime(2026, 10, 11, tzinfo=timezone.utc)))
        still_waiting = MaintenanceReport(plan=[(group, "review")])
        still_waiting.observe(self.state, "2026-10-14T10:00:00Z")
        self.assertTrue(pressure_issues(still_waiting.queue_details(), trend,
                                        datetime(2026, 10, 14, 10, tzinfo=timezone.utc)))


class StatusTests(MaintenanceTestCase):
    def catalog_status(self, text, *, written_at=None):
        record = self.save(text, scope="project", source="observed")
        self.store.set_note(record.id, headline="Temporary status", system_id=None, facet="status",
                            written_by="catalog", now=written_at or self.clock())
        return record

    def test_routine_review_leaves_status_searchable_until_it_expires(self) -> None:
        from knowitall2.learning.maintenance import member_key, retire_old_status

        status = self.catalog_status("The alpha nightly build is currently red after a compiler crash.")
        self.save("The alpha releases run in a separate pipeline.", scope="project")
        reviewer = FakeReviewer([[]])
        report = self.run_maintenance(reviewer)
        self.assertEqual(1, report.queue_details()["expiring_versions"])
        self.assertEqual(1, report.queue_details()["expiring_unreviewed_versions"])
        self.assertEqual(1, report.queue_details()["first_completed"])
        self.assertNotIn(f"[{status.id}] for review", reviewer.texts[0])
        self.assertIsNone(self.store.review(member_key(status)))
        self.assertIn(status.id, self.memory.recall("alpha nightly build compiler crash", project_path=self.project))

        self.clock.value = "2026-10-05T12:00:00Z"
        self.assertEqual(1, retire_old_status(self.memory))
        self.assertNotIn(status.id, self.memory.recall("alpha nightly build compiler crash", project_path=self.project))

    def test_reconfirmed_reclassified_and_overdue_statuses_return_to_review(self) -> None:
        overdue = self.catalog_status("The alpha nightly build is temporarily red.")
        self.clock.value = "2026-10-02T12:00:00Z"
        reconfirmed = self.catalog_status("The alpha import currently has a backlog.")
        reclassified = self.catalog_status("The alpha maintenance window is active.")
        stale = self.catalog_status("The alpha queue has a stuck export job.", written_at="2026-10-01T12:00:00Z")
        self.clock.value = "2026-10-06T12:00:00Z"
        self.assertEqual(reconfirmed.id, self.save(reconfirmed.text, scope="project", source="observed").id)
        self.store.set_note(reclassified.id, headline="Maintenance window", system_id=None, facet="procedure",
                            written_by="catalog", now=self.clock())

        planned = {record.id: status for group, status in plan(self.memory) for record in group.members}
        self.assertEqual({record.id: "review" for record in (overdue, reconfirmed, reclassified, stale)}, planned)

    def test_status_deferral_uses_fresh_labels_after_provisional_promotion(self) -> None:
        from knowitall2.commands import COMMAND_TAG
        from knowitall2.learning.settle import _confirm
        from knowitall2.memory import DISPUTED_TAG, PROVISIONAL_TAG

        promoted = self.catalog_status("The alpha inventory is disabled today.")
        disputed = self.catalog_status("The alpha parity check currently returns two alerts.")
        command = self.catalog_status("The alpha smoke check currently exits early from its console.")
        self.store.set_tags(promoted.id, [PROVISIONAL_TAG], now=self.clock())
        self.clock.value = "2026-09-28T12:00:00Z"
        _confirm(self.memory, self.store.get(promoted.id))
        self.store.set_tags(disputed.id, [DISPUTED_TAG], now=self.clock())
        self.store.set_tags(command.id, [COMMAND_TAG + "git status"], now=self.clock())
        for record in (promoted, disputed, command):
            self.store.set_note(record.id, headline="Temporary status", system_id=None, facet="status",
                                written_by="catalog", now=self.clock())

        planned = {record.id: status for group, status in plan(self.memory) for record in group.members}
        self.assertEqual({promoted.id: "expiring", disputed.id: "review", command.id: "review"}, planned)

    def test_explicit_recheck_and_receipt_retention_survive_status_deferral(self) -> None:
        from knowitall2.learning.maintenance import _protect_record, member_key, queue_recheck

        requested = self.catalog_status("The alpha copy uses the legacy SFTP service today.")
        protected = self.catalog_status("The alpha copy currently goes through the route on SFTP.")
        expiring = self.catalog_status("The alpha status monitor is returning unusual timeouts.")
        evidence = self.save("The alpha file delivery method moved to an object store.", scope="project",
                             source="observed")
        self.assertTrue(queue_recheck(self.memory, requested, evidence, evidence_only=True))
        _protect_record(self.memory, protected)
        old_receipt = member_key(expiring)
        self.store.record_review(old_receipt, scope_key="maintenance:members", outcome="reviewed",
                                 now="2025-09-25T12:00:00Z")

        reviewer = FakeReviewer([[]])
        report = self.run_maintenance(reviewer, budget=1)
        self.assertEqual(1, report.queue_details()["expiring_versions"])
        self.assertEqual(1, report.queue_details()["requested_completed"])
        self.assertIn(f"[{requested.id}] for review", reviewer.texts[0])
        self.assertIn(f"[{protected.id}] for review", reviewer.texts[0])
        self.assertNotIn(f"[{expiring.id}] for review", reviewer.texts[0])
        self.assertEqual("2025-09-25T12:00:00Z", self.store.review(old_receipt)["reviewed_at"])

    def test_a_status_lasts_a_week_unless_it_is_confirmed(self) -> None:
        # What the catalog files as a status (a current state that will change) goes out of date: the 2026-10-12
        # review found one in six new memories was status. It is kept out of briefings, and goes after a week.
        from knowitall2.learning.maintenance import retire_old_status

        def status(text: str, **options):
            record = self.memory.remember(text, project_path=self.project, scope="project", **options).record
            self.store.set_note(record.id, headline=text, system_id=None, facet="status", written_by="catalog",
                                now=self.clock())
            return record

        old = status("The alpha nightly build is failing on the lint step.")
        said = status("The alpha release is frozen until the audit finishes.", kind="decision", source="user")
        self.clock.value = "2026-10-01T12:00:00Z"
        fresh = status("The alpha staging server is down for upgrades.")
        renewed = status("The alpha queue holds 40 jobs.")
        self.clock.value = "2026-10-03T12:00:00Z"
        self.memory.confirm(renewed.id)
        self.clock.value = "2026-10-05T12:00:00Z"
        self.assertEqual(1, retire_old_status(self.memory))
        self.assertEqual(["retired", "active", "active", "active"],
                         [self.store.get(record.id).status for record in (old, said, fresh, renewed)])
        self.assertIn("status", self.store.get(old.id).retired_reason)

    def test_a_weaker_repeat_does_not_keep_a_status_from_expiring(self) -> None:
        # F3: an inference repeating an observed status is no new evidence that it still holds; an observation is.
        from knowitall2.learning.maintenance import retire_old_status

        said_again = self.catalog_status("The alpha nightly build is currently red.")
        seen_again = self.catalog_status("The alpha import currently has a backlog.")
        self.clock.value = "2026-10-03T12:00:00Z"
        Memory(self.store, agent="codex", clock=self.clock).remember(
            "The alpha nightly build is currently red.", project_path=self.project, scope="project", source="inferred")
        Memory(self.store, agent="codex", clock=self.clock).remember(
            "The alpha import currently has a backlog.", project_path=self.project, scope="project",
            source="observed", session="s-later")
        self.clock.value = "2026-10-05T12:00:00Z"
        self.assertEqual(1, retire_old_status(self.memory))
        self.assertEqual(("retired", "active"), (self.status(said_again.id), self.status(seen_again.id)))

    def test_a_status_learned_from_an_earlier_chat_still_waits_for_expiry(self) -> None:
        # Its confirmation is the chat's time, before it was saved: that is not "confirmed since it was saved".
        from knowitall2.learning.maintenance import _can_wait_for_expiry

        record = self.memory.remember("The alpha nightly build is currently red.", project_path=self.project,
                                      scope="project", source="observed", evidence_at="2026-09-26T12:00:00Z").record
        self.store.set_note(record.id, headline="Temporary status", system_id=None, facet="status",
                            written_by="catalog", now=self.clock())
        note = self.store.notes_for([record.id])[record.id]
        record = self.store.get(record.id)
        self.assertEqual("2026-09-26T12:00:00Z", record.confirmed_at)
        from datetime import datetime, timezone
        self.assertTrue(_can_wait_for_expiry(record, note, datetime(2026, 9, 20, tzinfo=timezone.utc)))


class TurnTests(StatusTests):
    """Maintenance works only while the maintenance turn is this computer's."""

    def test_a_run_whose_turn_ends_applies_nothing_more_and_marks_nothing_failed(self) -> None:
        from knowitall2.learning.maintenance import _failed_key, member_key

        first = self.save("The alpha build server is build01.", scope="project")
        second = self.save("The alpha deploy target is web02.", scope="project")
        answers = iter([True, False])   # before the call, and no longer once it answered
        reviewer = FakeReviewer([ReviewResult([], {first.id, second.id})])
        report = maintain(memory=self.memory, reviewer=reviewer, state=self.state, budget=10, dry_run=False,
                          still_ours=lambda: next(answers, False))
        self.assertTrue(report.turn_lost)
        self.assertEqual(1, report.calls)                 # the call that ran stays charged
        self.assertEqual(1, len(self.state.calls))
        for record in (first, second):                    # its answer is not applied, and nothing failed
            self.assertIsNone(self.store.review(member_key(record)))
            self.assertIsNone(self.store.review(_failed_key(record)))
        self.assertIn("turn ended", report.describe(dry_run=False))

    def test_a_run_without_its_turn_makes_no_call(self) -> None:
        self.save("The alpha build server is build01.", scope="project")
        reviewer = FakeReviewer([])
        report = maintain(memory=self.memory, reviewer=reviewer, state=self.state, budget=10, dry_run=False,
                          still_ours=lambda: False)
        self.assertEqual((True, 0, []), (report.turn_lost, report.calls, reviewer.texts))

    def test_expiry_reads_each_status_again_and_keeps_a_protected_or_newly_confirmed_one(self) -> None:
        from knowitall2.learning.maintenance import _protect_record, retire_old_status

        protected = self.catalog_status("The alpha nightly build is temporarily red.")
        confirmed = self.catalog_status("The alpha import currently has a backlog.")
        plain = self.catalog_status("The alpha queue has a stuck export job.")
        _protect_record(self.memory, protected)
        self.clock.value = "2026-10-05T12:00:00Z"
        listed = self.store.with_facet("status")
        # Confirmed (by a chat, through the MCP server) after the list was read.
        self.store.confirm(confirmed.id, verification=confirmed.verification, now="2026-10-05T11:00:00Z")
        with mock.patch.object(self.store, "with_facet", return_value=listed):
            self.assertEqual(1, retire_old_status(self.memory))
        self.assertEqual(("active", "active", "retired"),
                         (self.status(protected.id), self.status(confirmed.id), self.status(plain.id)))

    def test_expiry_stops_when_the_turn_ends(self) -> None:
        from knowitall2.learning.maintenance import retire_old_status

        first = self.catalog_status("The alpha nightly build is temporarily red.")
        self.clock.value = "2026-10-05T12:00:00Z"
        self.assertEqual(0, retire_old_status(self.memory, still_ours=lambda: False))
        self.assertEqual("active", self.status(first.id))


class StatusKindTests(MaintenanceTestCase):
    def test_only_a_fact_or_note_filed_as_status_goes_after_a_week(self) -> None:
        # Candidate review, C-L9: decisions, procedures, and lessons are never statuses.
        from knowitall2.learning.maintenance import retire_old_status

        kept = self.memory.remember("To restart alpha, run make restart.", project_path=self.project, scope="project",
                                    kind="procedure").record
        gone = self.memory.remember("The alpha build is red today.", project_path=self.project, scope="project").record
        for record in (kept, gone):
            self.store.set_note(record.id, headline=record.text, system_id=None, facet="status", written_by="catalog",
                                now=self.clock())
        self.clock.value = "2026-10-10T12:00:00Z"
        self.assertEqual(1, retire_old_status(self.memory))
        self.assertEqual(("active", "retired"), (self.status(kept.id), self.status(gone.id)))
        self.assertEqual(1, len(self.store.events(kinds=["change"])))

    def test_memory_reviews_never_count_as_group_reviews(self) -> None:
        # Candidate review, C-L1: they set the groups' 6-hour throttle and hid a stalled maintenance.
        from knowitall2.learning.maintenance import mark_reviewed

        record = self.memory.remember("The NAS is nas01.").record
        mark_reviewed(self.memory, [record])
        self.assertIsNone(self.store.last_review("global"))


class PlanTests(MaintenanceTestCase):
    def test_a_small_scope_is_one_group_and_a_lone_memory_is_not_reviewed(self) -> None:
        for text in ("The NAS is nas01.", "The router is rtr01.", "The printer is prn01."):
            self.save(text)
        self.save("We release from the main branch.", kind="decision")
        planned = [(group.label, len(group.members), status) for group, status in plan(self.memory)]
        self.assertEqual([("global", 3, "review"), ("project alpha", 1, "too small")], planned)

    def test_large_scopes_are_clustered_by_shared_words(self) -> None:
        routers = [self.save(f"The homelab router runs dnsmasq for DHCP on VLAN {number}.").id for number in range(10, 20)]
        pools = [self.save(f"The NAS pool tank{number} uses ZFS mirrors with {number} disks.").id for number in range(10)]
        for word in ("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike "
                     "november oscar papa quebec romeo sierra tango").split():
            self.save(f"The {word} service keeps its logs in /var/log/{word}.")
        groups = build_groups(self.memory)
        self.assertEqual(40, sum(len(group.members) for group in groups))
        self.assertTrue(all(len(group.members) <= 30 for group in groups))
        for related in (routers, pools):
            homes = {index for index, group in enumerate(groups) for record in group.members if record.id in related}
            self.assertEqual(1, len(homes))

    def test_cluster_keeps_small_inputs_whole(self) -> None:
        records = [self.save(f"Fact number {word} about things.") for word in ("one", "two")]
        self.assertEqual([sorted(records, key=lambda record: (record.created_at, record.id))], cluster(records))

    def test_the_model_sees_ids_verification_and_dates(self) -> None:
        self.save("The NAS is nas01.", source="observed", subjects=["NAS"])
        self.save("Always tag releases.", kind="rule", source="user")
        [group] = build_groups(self.memory)
        rendered = render_group(group)
        self.assertIn("Memories in scope global (2), oldest first:", rendered)
        self.assertRegex(rendered, r"- \[k-[0-9a-f]+\] fact, observed in tool output, saved 2026-09-27, about NAS: ")
        self.assertIn("rule, stated by the user", rendered)


class GateTests(MaintenanceTestCase):
    def test_the_fullest_copy_replaces_duplicates_with_no_stronger_evidence(self) -> None:
        full = self.save("The NAS is nas01 at 10.0.0.5, reached over SSH.", source="observed")
        short = self.save("The NAS is nas01 at 10.0.0.5 and is reached over SSH.")
        self.save("The router is rtr01.")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "duplicate", "keep_id": full.id, "ids": [f"[{short.id}]"], "reason": "Same NAS address."},
        ]]))
        self.assertEqual({"merged duplicate": 1}, dict(report.changes))
        merged = self.store.get(short.id)
        self.assertEqual(("superseded", full.id), (merged.status, merged.superseded_by))
        self.assertEqual(f"maintenance: duplicate of [{full.id}]: Same NAS address.", merged.retired_reason)
        self.assertIn(f"[{short.id}]", self.memory.history())
        self.assertIn("is also still active", self.memory.restore(short.id, by_user=True))
        restored = self.store.get(short.id)
        self.assertEqual(("active", "user_stated"), (restored.status, restored.verification))

    def test_near_repeats_that_each_add_a_detail_are_combined_without_losing_one(self) -> None:
        # 2026-10-12: the gate turned down about 400 duplicate findings, each copy holding a detail the kept one
        # lacked; they stayed as repeats. Combining keeps every detail in one memory.
        first = self.save("The NAS nas01 shares media over SMB.", subjects=["NAS"])
        second = self.save("nas01 exports /volume1/media read-only.", subjects=["nas01"])
        other = self.save("The router is rtr01.")
        whole = "The NAS nas01 shares media over SMB, exporting /volume1/media read-only."
        combine = {"kind": "combine", "keep_id": "", "ids": [first.id, second.id], "text": whole, "reason": "Same share."}
        report = self.run_maintenance(FakeReviewer([[combine]]))
        self.assertEqual({"combined": 2}, dict(report.changes))
        holder = self.store.get(self.store.get(first.id).superseded_by)
        self.assertEqual((whole, "unverified", ["NAS", "nas01"]), (holder.text, holder.verification,
                                                                   list(holder.subjects)))
        self.assertEqual(holder.id, self.store.get(second.id).superseded_by)
        self.assertEqual("active", self.status(other.id))
        self.assertIn("combined into", self.store.get(second.id).retired_reason)

    def test_the_review_steers_near_repeats_that_each_hold_a_detail_to_combine(self) -> None:
        # The first live catch-up (2026-10-14): 303 duplicate findings were refused as "not the same statement",
        # because each copy held a detail; only 45 were combined.
        prompt = " ".join(REVIEW_PROMPT.split())
        self.assertIn('Before you report a "duplicate", check each copy against the one you keep', prompt)
        self.assertIn('report "combine" instead, never "duplicate"', prompt)
        self.assertIn("A duplicate whose copy holds such a detail is refused and changes nothing", prompt)

    def test_a_duplicate_refused_because_the_copies_differ_asks_nothing_and_is_counted(self) -> None:
        first = self.save("The NAS nas01 shares media over SMB.")
        second = self.save("nas01 exports /volume1/media read-only.")
        self.save("The router is rtr01.")
        reviewer = FakeReviewer([[{"kind": "duplicate", "keep_id": first.id, "ids": [second.id], "reason": "NAS."}]])
        report = self.run_maintenance(reviewer)
        self.assertEqual((1, 1), (report.calls, report.near_repeats))
        self.assertEqual(("active", "active"), (self.status(first.id), self.status(second.id)))
        self.assertEqual([], self.store.open_questions(limit=5))
        self.assertIn("Near-repeats found as duplicates but each holding a detail, left for combining: 1.",
                      report.describe(dry_run=False))

    def test_a_combination_that_loses_a_detail_or_mixes_evidence_is_refused(self) -> None:
        first = self.save("The NAS nas01 shares media over SMB.")
        second = self.save("nas01 exports /volume1/media read-only.")
        observed = self.save("nas01 answers on port 445.", source="observed")
        said = self.save("Never expose nas01 to the internet.", kind="decision", source="user", scope="global")
        cases = [
            ([first.id, second.id], "The NAS nas01 shares media over SMB, read-only.", "drops a name"),
            ([first.id, observed.id], "The NAS nas01 shares media over SMB on port 445.", "verified differently"),
            ([first.id, said.id], "The NAS nas01 shares media over SMB and is never exposed to the internet.",
             "the user's own words"),
            ([first.id, second.id], "nas01 SMB.", "missing or too long"),
        ]
        for ids, text, why in cases:
            with self.subTest(why=why):
                finding = {"kind": "combine", "keep_id": "", "ids": ids, "text": text, "reason": ""}
                report = self.run_maintenance(FakeReviewer([[finding]]))
                self.assertTrue(any(why in item for item in report.left_alone), report.left_alone)
                self.assertTrue(all(self.status(item) == "active" for item in ids))
                self.store.connection.execute("DELETE FROM reviews")
        # No text at all is no usable combination: refused before applying, and it settles neither record.
        self.store.connection.execute("DELETE FROM reviews")
        finding = {"kind": "combine", "keep_id": "", "ids": [first.id, second.id], "text": "", "reason": ""}
        report = self.run_maintenance(FakeReviewer([[finding]]))
        self.assertEqual(1, report.changes["rejected (combined text missing)"])
        self.assertTrue(all(self.status(item) == "active" for item in (first.id, second.id)))

    def test_a_combination_keeps_the_words_that_carry_meaning(self) -> None:
        # Candidate review, C-M8: "nightly", "encrypted", "restic", "offsite" could vanish.
        from knowitall2.learning.maintenance import keeps_everything

        sources = ["NAS backups run nightly at 02:00 to /volume1/backups and are encrypted with restic.",
                   "NAS backups are kept for 30 days on the offsite bucket."]
        self.assertFalse(keeps_everything(sources, "NAS backups run at 02:00 to /volume1/backups, kept 30 days."))
        self.assertTrue(keeps_everything(sources, "NAS backups run nightly at 02:00 to /volume1/backups, encrypted "
                                                  "with restic, and are kept for 30 days on the offsite bucket."))

    def test_combination_cannot_add_an_exception(self):
        a = self.save("Iris reports are visible only to staff.")
        b = self.save("Iris reports are visible only to staff except public samples.")
        self.run_maintenance(FakeReviewer([[{"kind": "combine", "keep_id": "", "ids": [a.id, b.id],
                                             "text": b.text, "reason": ""}]]))
        self.assertEqual(["active", "active"], [self.status(r.id) for r in (a, b)])

    def test_a_combined_memory_is_dated_like_its_newest_input_and_drops_a_dispute(self) -> None:
        first = self.save("The NAS nas01 shares media over SMB.", subjects=["NAS"])
        self.clock.value = "2026-09-28T12:00:00Z"
        second = self.save("nas01 exports /volume1/media read-only.", subjects=["nas01"])
        self.store.set_tags(second.id, ["disputed"], now=self.clock())
        self.clock.value = "2026-10-01T12:00:00Z"
        whole = "The NAS nas01 shares media over SMB, exporting /volume1/media read-only."
        self.run_maintenance(FakeReviewer([[{"kind": "combine", "keep_id": "", "ids": [first.id, second.id],
                                             "text": whole, "reason": ""}]]))
        holder = self.store.get(self.store.get(first.id).superseded_by)
        self.assertEqual(("2026-09-28T12:00:00Z", ()), (holder.created_at, tuple(holder.tags)))

    def test_combined_memories_of_unknown_evidence_time_keep_it_unknown(self) -> None:
        # Two undated imports combined got the newer one's save date as a confirmation.
        first = self.memory.remember("The NAS nas01 shares media over SMB.", project_path=self.project,
                                     subjects=["NAS"], undated=True).record
        self.clock.value = "2026-09-28T12:00:00Z"
        second = self.memory.remember("nas01 exports /volume1/media read-only.", project_path=self.project,
                                      subjects=["nas01"], undated=True).record
        self.clock.value = "2026-10-01T12:00:00Z"
        whole = "The NAS nas01 shares media over SMB, exporting /volume1/media read-only."
        self.run_maintenance(FakeReviewer([[{"kind": "combine", "keep_id": "", "ids": [first.id, second.id],
                                             "text": whole, "reason": ""}]]))
        holder = self.store.get(self.store.get(first.id).superseded_by)
        self.assertEqual(("2026-09-28T12:00:00Z", None), (holder.created_at, holder.confirmed_at))

    def test_a_combined_memory_is_confirmed_when_its_inputs_last_were(self) -> None:
        # F3: its evidence is the inputs' own, so its confirmation date is theirs, not its newest input's creation.
        first = self.save("The NAS nas01 shares media over SMB.", subjects=["NAS"])
        second = self.save("nas01 exports /volume1/media read-only.", subjects=["nas01"])
        self.clock.value = "2026-09-30T12:00:00Z"
        self.memory.remember("The NAS nas01 shares media over SMB.", project_path=self.project, session="s-again")
        self.clock.value = "2026-10-01T12:00:00Z"
        whole = "The NAS nas01 shares media over SMB, exporting /volume1/media read-only."
        self.run_maintenance(FakeReviewer([[{"kind": "combine", "keep_id": "", "ids": [first.id, second.id],
                                             "text": whole, "reason": ""}]]))
        holder = self.store.get(self.store.get(first.id).superseded_by)
        self.assertEqual(("2026-09-27T12:00:00Z", "2026-09-30T12:00:00Z"), (holder.created_at, holder.confirmed_at))

    def test_a_better_verified_copy_is_never_retired_by_a_fuller_one(self) -> None:
        full = self.save("The NAS is nas01 at 10.0.0.5, reached over SSH as admin.")
        stated = self.save("The NAS is nas01.", source="user")
        also = self.save("The NAS is nas01 at 10.0.0.5; reached over SSH as admin.")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "duplicate", "keep_id": full.id, "ids": [stated.id, also.id], "reason": "Same NAS."},
        ]]))
        self.assertEqual({"kept (better verified)": 1, "merged duplicate": 1}, dict(report.changes))
        self.assertEqual(("active", "active", "superseded"), tuple(map(self.status, (full.id, stated.id, also.id))))

    def test_outdated_memories_follow_the_evidence_gates(self) -> None:
        old_seen = self.save("The CI runner is ci01.", source="observed")
        old_guess = self.save("The wiki is at wiki-old.example.test.")
        self.clock.value = "2026-09-27T13:00:00Z"
        new_guess = self.save("The CI runner moved to ci02.")
        new_seen = self.save("The wiki is at wiki.example.test.", source="observed")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "outdated", "keep_id": new_guess.id, "ids": [old_seen.id], "reason": "Moved."},
            {"kind": "outdated", "keep_id": new_seen.id, "ids": [old_guess.id], "reason": "Moved."},
        ]]))
        self.assertEqual({"question": 1, "replaced outdated": 1}, dict(report.changes))
        self.assertEqual(("active", "active"), (self.status(old_seen.id), self.status(new_guess.id)))
        self.assertEqual("superseded", self.status(old_guess.id))
        [question] = self.store.open_questions(limit=5)
        self.assertEqual([old_seen.id, new_guess.id], question["record_ids"])

    def test_a_status_the_user_mentioned_goes_but_what_they_want_stays(self) -> None:
        # What the user said once is context, not law (the user, 2026-10-11): a passing status goes like any other,
        # with no question; what the user wants is not a status.
        # All four in the project's work, where a preference said there is kept (the user, 2026-12-15).
        stated = self.save("I am rebuilding the NAS this week.", source="user", scope="project")
        wanted = self.save("Rebuild the NAS only on weekends.", kind="note", source="user", tags=["preference"])
        status = self.save("The VPN is currently disconnected.", scope="project")
        lesson = self.save("Restarting dnsmasq fixed DHCP.", kind="lesson", scope="project")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "snapshot", "keep_id": "", "ids": [stated.id, wanted.id, status.id, lesson.id],
             "reason": "Temporary."},
        ]]))
        self.assertEqual({"retired snapshot": 2, "kept (the user's own)": 1, "kept (lesson)": 1}, dict(report.changes))
        self.assertEqual(("retired", "active", "retired", "active"),
                         tuple(map(self.status, (stated.id, wanted.id, status.id, lesson.id))))
        self.assertEqual(0, self.store.count_open_questions())

    def test_merged_copies_of_a_preference_count_each_chat_once(self) -> None:
        # Review 2026-10-11, R-L3: the user's preference said in two chats counted one chat once merged, and when
        # the newer words took over the merge, the older words' chat dropped out. A copy from the same chat, or one
        # saved without a chat (an agent's remember), still adds none (N-M2).
        def said(text: str, session: str | None):
            return self.memory.remember(text, kind="note", tags=["preference"], source="user",
                                        project_path=self.project, session=session).record

        self.clock.value = "2026-09-01T10:00:00Z"
        first = said("Keep deploy notes short.", "chat-1")
        same_chat = said("Keep deploy notes: short.", "chat-1")
        no_chat = said("Keep deploy notes, short.", None)
        empty = said("Keep deploy notes; short.", "")
        second = said("Keep deploy-notes short.", "chat-2")
        older = said("Squash fixup commits before merging.", "chat-4")
        self.clock.value = "2026-10-01T10:00:00Z"
        newer = said("Squash fixup commits, before merging.", "chat-5")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "duplicate", "keep_id": first.id, "ids": [same_chat.id, no_chat.id, empty.id, second.id],
             "reason": "Same preference."},
            {"kind": "duplicate", "keep_id": older.id, "ids": [newer.id], "reason": "Same preference."},
        ]]))
        self.assertEqual({"merged duplicate": 5}, dict(report.changes))
        self.assertEqual(("active", "superseded"), (self.status(first.id), self.status(older.id)))
        self.assertEqual({"chat-1", "chat-2"}, self.store.said_in_sessions(first.id))
        self.assertEqual({"chat-4", "chat-5"}, self.store.said_in_sessions(newer.id))

    def test_the_users_rules_merge_and_a_newer_one_replaces_an_older(self) -> None:
        tag = self.save("Always tag releases before deploying them.", kind="rule", source="user")
        tag_again = self.save("Always tag releases, before deploying them.", kind="rule", source="user")
        old_host = self.save("Deploy from the build01 host.", kind="rule", source="user")
        self.clock.value = "2026-09-27T13:00:00Z"
        new_host = self.save("Deploy from the build02 host.", kind="rule", source="user")
        signed_tags = self.save("Sign every tag, with GPG", kind="rule", source="user")
        noted = self.save("Sign every tag with GPG.", kind="note", source="user")  # the same words, but a note
        sign = self.save("Sign every commit with GPG.", kind="rule", source="user")
        sign_again = self.save("Sign every commit, with GPG", kind="rule", source="user")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "duplicate", "keep_id": tag.id, "ids": [tag_again.id], "reason": "Same rule."},
            {"kind": "outdated", "keep_id": new_host.id, "ids": [old_host.id], "reason": "Moved."},
            {"kind": "duplicate", "keep_id": noted.id, "ids": [signed_tags.id], "reason": "Same."},
            {"kind": "duplicate", "keep_id": sign.id, "ids": [sign_again.id], "reason": "Same rule."},
        ]]))
        self.assertEqual({"merged duplicate": 3, "replaced outdated": 1}, dict(report.changes))
        for record in (tag, new_host, signed_tags, sign):
            self.assertEqual("active", self.status(record.id))
        # A note that says what a rule says goes into the rule, never the other way round.
        for record in (tag_again, old_host, noted, sign_again):
            self.assertEqual("superseded", self.status(record.id))
        self.assertEqual(signed_tags.id, self.store.get(noted.id).superseded_by)
        self.assertEqual(0, self.store.count_open_questions())

    def test_a_memory_is_outdated_only_by_a_newer_one_at_least_as_strong(self) -> None:
        # Review 2026-10-11, L-M4 and N-M5: the model took the September preference for the newer one, and the
        # user's October words, which say the opposite, were replaced by it.
        self.clock.value = "2026-09-01T10:00:00Z"
        september = self.save("Use merge commits for feature branches in the homelab repo.", kind="note",
                              source="user", tags=["preference"])
        stated = self.save("The build server is build01.", source="user")
        self.clock.value = "2026-10-10T10:00:00Z"
        october = self.save("Use rebase, not merge commits, for feature branches in the homelab repo.", kind="note",
                            source="user", tags=["preference"])
        seen = self.save("The build server is build02.", source="observed")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "outdated", "keep_id": september.id, "ids": [october.id], "reason": "The older one is current."},
            {"kind": "outdated", "keep_id": seen.id, "ids": [stated.id], "reason": "Moved."},
        ]]))
        self.assertEqual({"kept (not newer)": 1, "question": 1}, dict(report.changes))
        self.assertEqual(["active"] * 4, [self.status(item.id) for item in (september, october, stated, seen)])
        self.assertEqual([f"outdated [{october.id}] by [{september.id}] left alone: not newer "
                          "(the model said: The older one is current.)"], report.left_alone)

    def test_duplicates_merge_only_when_they_say_the_same_thing(self) -> None:
        # Review 2026-10-11, L-M4: two different rules of the user's were merged as duplicates, and one was lost.
        force = self.save("Always ask before force-pushing any branch.", kind="rule", source="user")
        main = self.save("Never push directly to the main branch of a repository with CI.", kind="rule",
                         source="user")
        early = self.save("The nightly backup of the build server to the NAS share starts at 02:00 every day, "
                          "keeps fourteen daily copies, and mails a short report to the admin mailbox afterwards.")
        late = self.save("The nightly backup of the build server to the NAS share starts at 04:00 every day, "
                         "keeps fourteen daily copies, and mails a short report to the admin mailbox afterwards.")
        squash = self.save("In the homelab repo, squash fixup commits before opening a merge request, so the "
                           "history stays short and readable for every reviewer who looks at it later.",
                           kind="note", source="user", tags=["preference"])
        never = self.save("In the homelab repo, never squash fixup commits before opening a merge request, so the "
                          "history stays short and readable for every reviewer who looks at it later.",
                          kind="note", source="user", tags=["preference"])
        sign = self.save("Sign every commit with GPG.", kind="rule", source="user")
        sign_again = self.save("Sign every commit, with GPG", kind="rule", source="user")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "duplicate", "keep_id": force.id, "ids": [main.id], "reason": "Both are about pushing."},
            {"kind": "duplicate", "keep_id": early.id, "ids": [late.id], "reason": "Same backup."},
            {"kind": "duplicate", "keep_id": squash.id, "ids": [never.id], "reason": "Same preference."},
            {"kind": "duplicate", "keep_id": sign.id, "ids": [sign_again.id], "reason": "Same rule."},
        ]]))
        self.assertEqual({"kept (not the same statement)": 3, "merged duplicate": 1}, dict(report.changes))
        self.assertEqual(["active"] * 7, [self.status(item.id) for item in (force, main, early, late, squash, never,
                                                                              sign)])
        self.assertEqual("superseded", self.status(sign_again.id))
        # The preferences are reviewed with their project's memories, apart from the global ones, so the order of
        # what was left alone depends on the order of those groups.
        self.assertCountEqual([f"duplicate [{main.id}] of [{force.id}]", f"duplicate [{late.id}] of [{early.id}]",
                               f"duplicate [{never.id}] of [{squash.id}]"],
                              [item.split(" left alone")[0] for item in report.left_alone])

    def test_learned_copies_in_other_words_merge_unless_a_number_or_a_not_differs(self) -> None:
        # One quirk was learned 66 times in different words (2026-10-11): learned copies merge on the model's word,
        # as long as the copy's numbers are in the kept memory and neither turns the other around.
        full = self.save("The build host's Docker daemon listens on port 2376 with TLS; connect with "
                         "`docker --tlsverify -H build1.example.test:2376`.")
        terse = self.save("On build1.example.test, Docker listens on port 2376 with TLS.")
        other_port = self.save("Docker on build1.example.test is reached over TLS on port 2377.")
        turned = self.save("The build host's Docker daemon does not listen on port 2376 with TLS.")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "duplicate", "keep_id": full.id, "ids": [terse.id, other_port.id, turned.id],
             "reason": "Same daemon."},
        ]]))
        self.assertEqual({"merged duplicate": 1, "kept (not the same statement)": 2}, dict(report.changes))
        self.assertEqual(["active", "superseded", "active", "active"],
                         [self.status(item.id) for item in (full, terse, other_port, turned)])

    def test_copies_naming_another_product_are_no_duplicates(self) -> None:
        # Review 2026-10-11, R-L2: learned copies naming PostgreSQL and MySQL merged on the model's word, so a fact
        # that contradicts another was retired as a duplicate instead of raising a conflict. A copy's proper names
        # must all be in the kept memory, in any case.
        postgres = self.save("The inventory service stores its data in PostgreSQL on the shared database host.")
        mysql = self.save("The inventory service keeps its data in MySQL.")
        lower = self.save("The inventory service stores its data in postgresql.")
        coral = self.save("The NVR runs Frigate with the Coral TPU detector.")
        openvino = self.save("The NVR runs Frigate with the OpenVINO detector.")
        # In nearly the same words too: the copy names another product.
        long_postgres = self.save("The inventory service in the homelab stores all of its order and customer data in "
                                  "PostgreSQL on the shared database host, with nightly dumps kept for a week.")
        long_mysql = self.save("The inventory service in the homelab stores all of its order and customer data in "
                               "MySQL on the shared database host, with nightly dumps kept for a week.")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "duplicate", "keep_id": postgres.id, "ids": [mysql.id, lower.id], "reason": "Same database."},
            {"kind": "duplicate", "keep_id": coral.id, "ids": [openvino.id], "reason": "Same detector."},
            {"kind": "duplicate", "keep_id": long_postgres.id, "ids": [long_mysql.id], "reason": "Same database."},
        ]]))
        self.assertEqual({"merged duplicate": 1, "kept (not the same statement)": 3}, dict(report.changes))
        self.assertEqual(["active", "active", "superseded", "active", "active", "active", "active"],
                         [self.status(item.id) for item in (postgres, mysql, lower, coral, openvino, long_postgres,
                                                            long_mysql)])

    def test_the_users_newer_words_hold_a_duplicate_of_theirs(self) -> None:
        self.clock.value = "2026-09-01T10:00:00Z"
        older = self.save("Keep deploy notes short.", kind="note", source="user", tags=["preference"])
        self.clock.value = "2026-10-01T10:00:00Z"
        newer = self.save("Keep deploy-notes short.", kind="note", source="user", tags=["preference"])
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "duplicate", "keep_id": older.id, "ids": [newer.id], "reason": "Same preference."},
        ]]))
        self.assertEqual({"merged duplicate": 1}, dict(report.changes))
        self.assertEqual(("superseded", newer.id), (self.status(older.id), self.store.get(older.id).superseded_by))

    def test_conflicts_become_questions_with_the_older_memory_first(self) -> None:
        first = self.save("Backups run at 02:00.")
        self.clock.value = "2026-09-27T13:00:00Z"
        second = self.save("Backups run at 04:00.")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "conflict", "keep_id": "", "ids": [second.id, first.id], "reason": "Different times."},
        ]]))
        self.assertEqual({"question": 1}, dict(report.changes))
        [question] = self.store.open_questions(limit=5)
        self.assertEqual([first.id, second.id], question["record_ids"])

    def test_bad_findings_are_rejected(self) -> None:
        first = self.save("The NAS is nas01.")
        second = self.save("The router is rtr01.")
        third = self.save("The printer is prn01.")
        pending = self.save("The switch is sw01.")
        other = self.save("We release from the main branch.", kind="decision")
        review.ask_still_true(self.memory, pending)
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "gossip", "keep_id": "", "ids": [first.id], "reason": ""},
            {"kind": "duplicate", "keep_id": first.id, "ids": [first.id], "reason": ""},
            {"kind": "duplicate", "keep_id": first.id, "ids": [other.id], "reason": ""},
            {"kind": "conflict", "keep_id": "", "ids": [first.id, second.id, third.id], "reason": ""},
            {"kind": "snapshot", "keep_id": "", "ids": [], "reason": ""},
            {"kind": "duplicate", "keep_id": first.id, "ids": [pending.id], "reason": ""},
        ]]))
        self.assertEqual({"rejected (kind)": 1, "rejected (ids)": 5}, dict(report.changes))
        self.assertTrue(all(self.status(item.id) == "active" for item in (first, second, third, pending, other)))


class ScheduleTests(MaintenanceTestCase):
    def test_unchanged_groups_cost_no_call_and_changes_wait_for_the_interval(self) -> None:
        first = self.save("The NAS is nas01.")
        second = self.save("nas01 is the NAS.")
        self.save("The router is rtr01.")
        duplicate = {"kind": "duplicate", "keep_id": first.id, "ids": [second.id], "reason": "Same."}
        self.assertEqual(1, self.run_maintenance(FakeReviewer([[duplicate]])).calls)
        self.assertEqual(0, self.run_maintenance(FakeReviewer([])).calls)
        self.save("The printer is prn01.")
        self.assertEqual(["waiting", "unchanged"], [status for _, status in plan(self.memory)])
        self.clock.value = "2026-09-27T19:00:00Z"
        reviewer = FakeReviewer([[]])
        self.assertEqual(1, self.run_maintenance(reviewer).calls)
        self.assertIn("The printer is prn01.", reviewer.texts[0])
        self.assertNotIn("nas01 is the NAS.", reviewer.texts[0])

    def test_only_groups_with_a_new_or_changed_memory_are_reviewed_again(self) -> None:
        # 2026-10-13: groups were rebuilt from scratch, so one change reshuffled many and nearly everything looked
        # due every day (148 groups waiting against 8 calls). Each memory's review is remembered instead.
        saved = [self.save(f"The homelab host {name} runs service number {number} for the lab.")
                 for number, name in enumerate(f"h{index:02d}" for index in range(45))]
        first = self.run_maintenance(FakeReviewer([[]] * 5))
        self.assertEqual(2, first.calls)
        self.memory.forget(saved[3].id, reason="gone")
        self.assertEqual({"unchanged"}, {status for _, status in plan(self.memory)})
        self.clock.value = "2026-09-28T12:00:00Z"
        self.save("The homelab host n99 runs the new metrics service for the lab.")
        statuses = [status for _, status in plan(self.memory)]
        self.assertEqual((1, len(statuses) - 1), (statuses.count("review"), statuses.count("unchanged")))
        self.run_maintenance(FakeReviewer([[]]))
        self.assertEqual({"unchanged"}, {status for _, status in plan(self.memory)})
        changed = self.memory.correct(saved[10].id, "The homelab host h10 runs service number 10 and 11 for the lab.")
        self.clock.value = "2026-09-29T12:00:00Z"
        due = [group for group, status in plan(self.memory) if status == "review"]
        self.assertEqual([[changed.record.id]], [[record.id for record in group.members if record.id == changed.record.id]
                                                 for group in due])

    def test_a_combined_memory_counts_as_reviewed_so_its_group_is_not_due_again(self) -> None:
        # After the first live catch-up (2026-10-14), 22 groups were due again at once: each held a combined
        # memory, new and so never reviewed, although it was made from memories reviewed in that same call.
        first = self.save("The NAS nas01 shares media over SMB.", subjects=["NAS"])
        second = self.save("nas01 exports /volume1/media read-only.", subjects=["nas01"])
        self.save("The router is rtr01.")
        whole = "The NAS nas01 shares media over SMB, exporting /volume1/media read-only."
        self.run_maintenance(FakeReviewer([[{"kind": "combine", "keep_id": "", "ids": [first.id, second.id],
                                             "text": whole, "reason": "Same share."}]]))
        self.assertEqual("superseded", self.status(first.id))
        self.clock.value = "2026-09-28T12:00:00Z"
        self.assertEqual(["unchanged"], [status for _, status in plan(self.memory)])

    def test_the_keeper_of_a_merge_or_a_replacement_is_not_due_again(self) -> None:
        # The keepers were in the group the call reviewed, unchanged, so they were reviewed with it.
        full = self.save("The NAS is nas01 at 10.0.0.5, reached over SSH.", source="observed")
        short = self.save("The NAS is nas01 at 10.0.0.5 and is reached over SSH.")
        old = self.save("The wiki is at wiki-old.example.test.")
        self.clock.value = "2026-09-27T13:00:00Z"
        new = self.save("The wiki is at wiki.example.test.", source="observed")
        self.run_maintenance(FakeReviewer([[
            {"kind": "duplicate", "keep_id": full.id, "ids": [short.id], "reason": "Same NAS."},
            {"kind": "outdated", "keep_id": new.id, "ids": [old.id], "reason": "Moved."},
        ]]))
        self.assertEqual(("superseded", "superseded"), (self.status(short.id), self.status(old.id)))
        self.clock.value = "2026-09-28T12:00:00Z"
        self.assertEqual(["unchanged"], [status for _, status in plan(self.memory)])

    def test_a_slow_sweep_looks_at_each_group_again_after_a_month(self) -> None:
        from knowitall2.learning.maintenance import SWEEP_DAYS

        for text in ("The NAS is nas01.", "The router is rtr01."):
            self.save(text)
        self.run_maintenance(FakeReviewer([[]]))
        self.clock.value = (datetime(2026, 9, 27, 12, tzinfo=timezone.utc) + timedelta(days=SWEEP_DAYS - 1)
                            ).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(["unchanged"], [status for _, status in plan(self.memory)])
        self.clock.value = (datetime(2026, 9, 27, 12, tzinfo=timezone.utc) + timedelta(days=SWEEP_DAYS + 1)
                            ).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(["review"], [status for _, status in plan(self.memory)])
        report = self.run_maintenance(FakeReviewer([]), budget=0)
        self.assertEqual(0, report.queue_details()["fresh_groups"])
        self.assertEqual(1, report.queue_details()["periodic_groups"])

    def test_batch_failures_isolate_targets_and_blocked_engines_charge_nothing(self) -> None:
        from knowitall2.learning.maintenance import member_key

        poison = self.save("The NAS is nas01.")
        stable = self.save("The router is rtr01.")
        blocked = self.run_maintenance(FakeReviewer([ExtractionError("Not logged in", blocking=True)]))
        self.assertIn("Not logged in", blocked.blocked)
        self.assertEqual(0, blocked.calls)

        self.assertEqual(1, self.run_maintenance(FakeReviewer([ExtractionError("bad answer")])).failed)
        isolated = [group for group, status in plan(self.memory) if status == "review"]
        self.assertEqual([[item.id] for item in sorted((poison, stable), key=lambda r: r.id)],
                         [[record.id for record in group.members] for group in isolated])

        class Reviewer:
            def review(self, text):
                if f"[{poison.id}] for review" in text:
                    raise ExtractionError("bad answer")
                return []

        self.assertEqual(1, self.run_maintenance(Reviewer()).failed)
        self.assertEqual(1, self.run_maintenance(Reviewer()).failed)
        self.assertEqual({"gave up", "unchanged"}, {status for _, status in plan(self.memory)})
        self.assertIn(member_key(stable), self.store.reviewed([member_key(stable)]))
        self.assertEqual(4, self.state.calls_since(self._long_ago()))

    def test_the_budget_defers_groups(self) -> None:
        for text in ("The NAS is nas01.", "The router is rtr01."):
            self.save(text)
        report = self.run_maintenance(FakeReviewer([]), budget=0)
        self.assertEqual((0, 1), (report.calls, report.deferred))
        self.assertEqual(1, report.queue_details()["fresh_groups"])
        completed = self.run_maintenance(FakeReviewer([[]]), budget=1).queue_details()
        self.assertEqual(0, completed["fresh_groups"])
        self.assertEqual(1, completed["completed_groups"])

    def test_dry_run_calls_nothing(self) -> None:
        for text in ("The NAS is nas01.", "The router is rtr01."):
            self.save(text)
        report = maintain(memory=self.memory, reviewer=None, state=None, budget=10, dry_run=True)
        described = report.describe(dry_run=True)
        self.assertIn("- global: 2 memories, review", described)
        self.assertIn("no model calls", described)

    def test_evidence_is_same_scope_and_preserves_an_existing_receipt(self) -> None:
        from knowitall2.learning.maintenance import mark_reviewed, member_key

        old = self.save("The project NAS serves media over SMB on nas01.", scope="project")
        outside = self.save("The project NAS serves media using SMB on nas01 in another network.", scope="global")
        mark_reviewed(self.memory, [old, outside])
        stored = self.store.reviewed([member_key(old)])[member_key(old)]
        self.clock.value = "2026-09-29T12:00:00Z"
        target = self.save("Users of project NAS nas01 should connect to the media share with SMB.", scope="project")
        reviewer = FakeReviewer([[{"kind": "snapshot", "ids": [old.id], "reason": "Not a target"}]])
        report = self.run_maintenance(reviewer)
        self.assertIn(f"[{target.id}] for review", reviewer.texts[0])
        self.assertIn(f"[{old.id}] evidence", reviewer.texts[0])
        self.assertNotIn(outside.id, reviewer.texts[0])
        self.assertEqual(stored, self.store.reviewed([member_key(old)])[member_key(old)])
        self.assertEqual({member_key(target)}, report.completed_versions)
        self.assertEqual({"rejected (evidence only)": 1}, dict(report.changes))

    def test_changed_evidence_invalidates_the_result_before_applying(self) -> None:
        from knowitall2.learning.maintenance import mark_reviewed, member_key

        old = self.save("The NAS is nas01 and serves media over SMB.")
        mark_reviewed(self.memory, [old])
        target = self.save("For the NAS nas01 media share, use SMB.")

        class Reviewer:
            def review(reviewer, text):
                self.assertIn(f"[{old.id}] evidence", text)
                self.store.set_verification(old.id, "observed", now=self.clock())
                return [{"kind": "duplicate", "keep_id": old.id, "ids": [target.id], "reason": "Same"}]

        report = self.run_maintenance(Reviewer())
        self.assertEqual({"skipped (review input changed)": 1}, dict(report.changes))
        self.assertEqual(set(), report.completed_versions)
        self.assertEqual("active", self.status(target.id))
        self.assertEqual({}, self.store.reviewed([member_key(target), member_key(self.store.get(old.id))]))

    def test_opening_a_question_does_not_complete_held_targets(self) -> None:
        from knowitall2.learning.maintenance import member_key

        old = self.save("The NAS nas01 SMB listener uses port 1445.")
        new = self.save("The NAS nas01 SMB listener now uses port 445.")
        finding = {"kind": "conflict", "ids": [old.id, new.id], "reason": "Ports disagree"}
        report = self.run_maintenance(FakeReviewer([[finding]]))
        self.assertEqual({old.id, new.id}, self.store.open_question_record_ids())
        self.assertEqual(set(), report.completed_versions)
        self.assertEqual({}, self.store.reviewed([member_key(old), member_key(new)]))
        fresh_plan = self.run_maintenance(FakeReviewer([]), budget=0).queue_details()
        self.assertEqual(2, fresh_plan["held_versions"])

    def test_outdated_evidence_gets_its_own_target_before_replacement(self) -> None:
        from knowitall2.learning.maintenance import mark_reviewed, member_key

        old = self.save("The project NAS nas01 SMB listener uses port 1445.", source="observed")
        mark_reviewed(self.memory, [old])
        self.clock.value = "2026-09-29T12:00:00Z"
        new = self.save("The project NAS nas01 SMB listener uses port 445.", source="observed")
        finding = {"kind": "outdated", "keep_id": new.id, "ids": [old.id], "reason": "New configured port"}
        first = self.run_maintenance(FakeReviewer([[finding]]))
        self.assertEqual({"queued (evidence needs review)": 1}, dict(first.changes))
        self.assertEqual("active", self.status(old.id))
        reviewer = FakeReviewer([[finding]])
        second = self.run_maintenance(reviewer)
        self.assertIn(f"[{old.id}] for review", reviewer.texts[0])
        self.assertIn(f"[{new.id}] evidence", reviewer.texts[0])
        self.assertEqual({"replaced outdated": 1}, dict(second.changes))
        self.assertEqual("superseded", self.status(old.id))
        self.assertEqual({member_key(old)}, second.completed_versions)

    def test_full_batches_preserve_each_requested_comparator_and_defer_the_tail(self) -> None:
        from knowitall2.learning.maintenance import MAX_PROMPT_ROWS, _requested_key, mark_reviewed, queue_recheck

        tail = " Use the approved listener when validating the production service." * 14
        old = [self.save(f"Service {n} uses port 8080.{tail}") for n in range(19)]
        self.clock.value = "2026-09-29T12:00:00Z"
        keepers = [self.save(f"Service {n} uses port 8081.{tail}") for n in range(19)]
        mark_reviewed(self.memory, old + keepers)
        for target, keeper in zip(old, keepers):
            self.assertTrue(queue_recheck(self.memory, target, keeper))
        self.memory.forget(keepers[-1].id, reason="missing comparator")

        reviewer = FakeReviewer([[], []])
        report = self.run_maintenance(reviewer, budget=2)
        self.assertEqual(2, report.calls)
        self.assertEqual(18, report.queue_details()["requested_completed"])
        self.assertEqual(18, report.queue_details()["targets_with_comparator"])
        self.assertEqual(1, report.queue_details()["missing_evidence_versions"])
        for target, keeper in zip(old[:-1], keepers[:-1]):
            prompt, = (text for text in reviewer.texts if f"[{target.id}] for review" in text)
            self.assertIn(f"compare with [{keeper.id}]", prompt)
            self.assertIn(f"[{keeper.id}] evidence", prompt)
            self.assertLessEqual(sum(line.startswith("- [") for line in prompt.splitlines()), MAX_PROMPT_ROWS)
        self.assertIsNotNone(self.store.review(_requested_key(old[-1])))

    def test_current_review_receipts_survive_pruning_and_a_failed_rotation(self) -> None:
        from knowitall2.learning.maintenance import member_key, mark_reviewed

        rows = [self.save(text) for text in ("The NAS is nas01.", "The router is rtr01.")]
        mark_reviewed(self.memory, rows)
        receipts = self.store.reviewed([member_key(record) for record in rows])
        self.clock.value = "2027-11-02T12:00:00Z"
        failed = self.run_maintenance(FakeReviewer([ExtractionError("bad answer")]), budget=1)
        self.assertEqual(1, failed.failed)
        self.assertEqual(receipts, self.store.reviewed(list(receipts)))
        self.assertEqual({"periodic"}, {group.review_class for group, status in plan(self.memory) if status == "review"})

    def test_a_label_only_change_keeps_the_review_and_a_new_wording_does_not(self) -> None:
        # 2026-12-05: relabelling 1,265 memories observed -> unverified (label only) sent all of them back to a
        # first review.
        from knowitall2.learning.maintenance import mark_reviewed, member_key, reviewed_versions

        relabelled, reworded = [self.save(text) for text in ("The NAS is nas01.", "The router is rtr01.")]
        mark_reviewed(self.memory, [relabelled, reworded])
        reviewed_at = self.store.reviewed([member_key(relabelled)])[member_key(relabelled)]
        self.clock.value = "2026-09-28T12:00:00Z"
        self.store.set_verification(relabelled.id, "observed", now=self.clock.value)
        changed = self.memory.remember("The router is rtr02.", project_path=self.project).record
        self.store.retire(reworded.id, reason="reworded", now=self.clock.value)
        relabelled = self.store.get(relabelled.id)
        self.assertEqual({member_key(relabelled): reviewed_at}, reviewed_versions(self.store, [relabelled]))
        due = {record.id for group, status in plan(self.memory) if group.review_class == "first"
               for record in group.members}
        self.assertNotIn(relabelled.id, due)
        self.assertIn(changed.id, due)
        self.assertEqual({}, self.store.reviewed([member_key(relabelled)]))  # nothing written while planning

    def test_final_pass_near_repeats_kept_earlier_are_credited_once_by_their_journal_version(self) -> None:
        from knowitall2.learning.maintenance import (
            credit_final_pass_comparisons, member_key, record_review_dispositions,
        )

        near, gone, other = [self.save(text) for text in
                             ("The NAS is nas01 on VLAN 20.", "The router is rtr01.", "The switch is sw01.")]
        record_review_dispositions(self.memory, [(near, "kept (repeat would lose details)"),
                                                 (gone, "kept (correction would lose details)"),
                                                 (other, "saved")], source="final learning")
        self.store.retire(gone.id, reason="replaced", now=self.clock.value)
        self.clock.value = "2026-09-29T12:00:00Z"
        self.assertEqual(0, credit_final_pass_comparisons(self.memory, still_ours=lambda: False))  # not our turn
        self.assertEqual({}, self.store.reviewed([member_key(near)]))
        self.assertEqual(1, credit_final_pass_comparisons(self.memory, still_ours=lambda: True))
        self.assertEqual({member_key(near): "2026-09-27T12:00:00Z"}, self.store.reviewed([member_key(near)]))
        self.assertEqual({}, self.store.reviewed([member_key(other)]))
        self.assertNotIn(near.id, {record.id for group, _ in plan(self.memory) if group.review_class == "first"
                                   for record in group.members})
        self.store.delete_review(member_key(near))
        self.assertEqual(0, credit_final_pass_comparisons(self.memory))  # once
        report = self.run_maintenance(FakeReviewer([]), budget=0)
        report.credited_comparisons = 1
        self.assertIn("Counted as reviewed, without a call: 1", report.describe(dry_run=False))

    def test_sampling_uses_one_call_per_week_with_a_continuous_fresh_queue(self) -> None:
        from knowitall2.learning.maintenance import mark_reviewed

        old = [self.save(text) for text in ("The NAS uses SMB.", "The router uses DHCP.")]
        old += [self.save(text, scope="project") for text in ("The app uses Redis.", "The app uses TLS.")]
        mark_reviewed(self.memory, old)
        kinds = []
        for day in range(8):
            self.clock.value = f"2026-11-{day + 1:02}T12:00:00Z"
            self.save(f"The project wiki has a migration instruction for edition {day + 1}.")
            self.state = LearnerState(self.state.path)
            report = self.run_maintenance(FakeReviewer([[]]), budget=1)
            self.assertEqual(1, report.calls)
            kinds.append(self.state.calls[-1]["review_class"])
        self.assertEqual(["periodic"] + ["first"] * 6 + ["periodic"], kinds)

    def test_a_run_stopped_during_the_weekly_sample_makes_no_second_one_that_week(self) -> None:
        # Review finding F6: a stop after the sample's call started left the sample due, so the next run sampled
        # (and was charged) again.
        from knowitall2.learning.maintenance import mark_reviewed

        old = [self.save(text) for text in ("The NAS uses SMB.", "The router uses DHCP.")]
        mark_reviewed(self.memory, old)
        self.clock.value = "2026-11-01T12:00:00Z"
        self.save("The project wiki has a migration instruction for edition 1.")

        class Stopped:
            last_usage = last_attempt = None

            def review(self, text):
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.run_maintenance(Stopped(), budget=1)
        self.state = LearnerState(self.state.path)
        report = self.run_maintenance(FakeReviewer([[]]), budget=1)
        self.assertEqual((1, "first"), (report.calls, self.state.calls[-1]["review_class"]))

    def test_same_scope_refill_preserves_the_other_scopes_and_the_oldest_target(self) -> None:
        from collections import deque
        from knowitall2.learning.maintenance import Group, _admit_batch

        a, b, c = [self.save(f"Global service {n} uses port 3000.") for n in range(3)]
        other = self.save("The alpha web service uses port 4144.", scope="project")
        head = Group("global", "global", [a], review_class="first", target_limit=2)
        middle = Group(f"project:{other.project_id}", "project alpha", [other], review_class="first", target_limit=2)
        last = Group("global", "global", [b, c], review_class="first", target_limit=2)
        ready = deque([head, middle, last])
        packed = _admit_batch(self.memory, ready, set())
        self.assertEqual([a.id, b.id], [row.id for row in packed.targets])
        self.assertEqual([[other.id], [c.id]], [[row.id for row in batch.members] for batch in ready])

    def test_evidence_trigger_checks_the_exact_version_without_auto_editing_the_target(self) -> None:
        from knowitall2.learning.maintenance import queue_recheck

        old = self.save("The repository's standard deployment uses port 1445. Its recovery page is /status.")
        self.clock.value = "2026-09-29T12:00:00Z"
        newer = self.save("The repository's standard deployment uses port 445.", source="observed")
        self.assertTrue(queue_recheck(self.memory, old, newer, evidence_only=True))
        self.store.set_verification(newer.id, "unverified", now=self.clock())
        self.assertEqual(1, self.run_maintenance(FakeReviewer([]), budget=0).queue_details()["missing_evidence_versions"])
        refreshed = self.store.get(newer.id)
        self.assertTrue(queue_recheck(self.memory, old, refreshed, evidence_only=True))
        finding = {"kind": "outdated", "keep_id": newer.id, "ids": [old.id], "reason": "Port changed"}
        reviewed = self.run_maintenance(FakeReviewer([[finding]]), budget=1)
        self.assertEqual({"left for a checked correction": 1}, dict(reviewed.changes))
        self.assertEqual("active", self.status(old.id))
        self.assertFalse(queue_recheck(self.memory, old, refreshed, evidence_only=True))
        self.assertEqual(1, self.run_maintenance(FakeReviewer([]), budget=0).queue_details()["unresolved_corrections"])
        self.clock.value = "2027-02-01T12:00:00Z"
        follow_up = self.run_maintenance(FakeReviewer([[finding]]), budget=1)
        self.assertEqual({"left for a checked correction": 1}, dict(follow_up.changes))
        self.assertEqual("active", self.status(old.id))

    def test_a_recheck_created_during_an_ordinary_call_cannot_be_cleared_or_overwrite_the_record(self) -> None:
        from knowitall2.learning.maintenance import queue_recheck

        old = self.save("The NAS uses port 1445. Recovery uses the console at /status.")
        self.clock.value = "2026-09-29T12:00:00Z"
        newer = self.save("The NAS uses port 445.", source="observed")

        class DuringCall:
            def review(reviewer, text):
                self.assertTrue(queue_recheck(self.memory, old, newer, evidence_only=True))
                return [{"kind": "outdated", "ids": [old.id], "keep_id": newer.id, "reason": "Changed port"}]

        report = self.run_maintenance(DuringCall(), budget=1)
        self.assertEqual({"left for a checked correction": 1}, dict(report.changes))
        self.assertEqual("active", self.status(old.id))
        self.assertEqual(1, self.run_maintenance(FakeReviewer([]), budget=0).queue_details()["requested_versions"])

    def test_an_ordinary_outdated_finding_cannot_replace_a_compound_record(self) -> None:
        old = self.save("The NAS listens on port 1445. Recovery requires the serial console at /status.", source="observed")
        self.clock.value = "2026-09-29T12:00:00Z"
        newer = self.save("The NAS listens on port 445.", source="observed")
        finding = {"kind": "outdated", "keep_id": newer.id, "ids": [old.id], "reason": "New port"}
        report = self.run_maintenance(FakeReviewer([[finding]]), budget=1)
        self.assertEqual("active", self.status(old.id))
        self.assertEqual(old.text, self.store.get(old.id).text)
        self.assertEqual({"left for a checked correction": 1}, dict(report.changes))
        self.assertEqual(1, report.queue_details()["unresolved_corrections"])

    def test_a_requested_call_can_also_finish_fresh_work_without_mixing_receipts(self) -> None:
        from knowitall2.learning.maintenance import mark_reviewed, queue_recheck

        old = self.save("The NAS port is 1445.")
        self.clock.value = "2026-09-29T12:00:00Z"
        keeper = self.save("The NAS port is 445.", source="observed")
        pending = self.save("The network switch is mounted in rack 8.")
        mark_reviewed(self.memory, [old, keeper])
        self.assertTrue(queue_recheck(self.memory, old, keeper, evidence_only=True))
        review = FakeReviewer([[]])
        report = self.run_maintenance(review, budget=1)
        self.assertIn(f"[{pending.id}] for review", review.texts[0])
        self.assertEqual((1, 1, 1), (report.calls, report.queue_details()["first_completed"],
                                    report.queue_details()["requested_completed"]))

    def test_short_scopes_share_a_call_and_cross_scope_findings_are_rejected(self) -> None:
        from knowitall2.learning.maintenance import member_key

        global_port = self.save("The gateway listens on port 443.")
        router = self.save("The router serves DHCP on VLAN 1.")
        project_port = self.save("The project gateway listens on port 8443.", scope="project")
        app = self.save("The project app has four background workers.", scope="project")
        finding = {"kind": "outdated", "ids": [global_port.id], "keep_id": project_port.id, "reason": "Port changed"}
        reviewer = FakeReviewer([[finding]])
        report = self.run_maintenance(reviewer, budget=1)
        self.assertEqual(1, report.calls)
        self.assertIn("Memories in scope global", reviewer.texts[0])
        self.assertIn("Memories in scope project alpha", reviewer.texts[0])
        self.assertEqual({"rejected (cross-scope finding)": 1}, dict(report.changes))
        self.assertEqual({member_key(router), member_key(app)}, report.completed_versions)
        self.assertEqual("active", self.status(global_port.id))

    def test_a_rejected_cross_scope_finding_holds_receipts_without_blocking_valid_findings(self) -> None:
        from knowitall2.learning.maintenance import OMITTED_SCOPE, _failed_key, member_key

        global_port = self.save("The gateway listens on port 443.")
        router = self.save("The router serves DHCP on VLAN 1.")
        project_port = self.save("The project gateway listens on port 8443.", scope="project")
        app = self.save("The project app has four background workers.", scope="project")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "outdated", "ids": [global_port.id], "keep_id": project_port.id, "reason": "Port changed"},
            {"kind": "conflict", "ids": [global_port.id, router.id], "keep_id": "", "reason": "Disagree"},
        ]]), budget=1)
        self.assertEqual(1, report.changes["rejected (cross-scope finding)"])
        self.assertEqual(1, report.changes["question"])  # the valid finding still applied to global_port
        [question] = self.store.open_questions(limit=5)
        self.assertEqual({global_port.id, router.id}, set(question["record_ids"]))
        self.assertEqual({member_key(app)}, report.completed_versions)
        for record in (global_port, project_port):
            self.assertEqual(OMITTED_SCOPE, self.store.review(_failed_key(record))["scope_key"])
        self.assertEqual({member_key(app)}, set(self.store.reviewed(
            [member_key(row) for row in (global_port, router, project_port, app)])))

    def test_refilling_a_call_leaves_an_older_retry_queued_for_the_next_call(self) -> None:
        from collections import deque
        from knowitall2.learning.maintenance import Group, _admit_batch, _fill_call

        fresh = self.save("The global gateway uses port 444.")
        retry = self.save("The global NAS uses port 445.")
        spare = self.save("The project gateway uses port 8443.", scope="project")
        scope = f"project:{spare.project_id}"
        draft = _admit_batch(self.memory, deque([Group("global", "global", [fresh], review_class="first")]), set())
        pending = deque([Group("global", "global", [retry], review_class="first", retry=True),
                         Group(scope, "project alpha", [spare], review_class="first")])
        sections = _fill_call(self.memory, draft, pending, set())
        self.assertEqual([[fresh.id], [spare.id]], [[row.id for row in section.targets] for section in sections])
        self.assertEqual([[retry.id]], [[row.id for row in group.members] for group in pending])

    @staticmethod
    def _long_ago():
        from datetime import datetime, timezone

        return datetime(2000, 1, 1, tzinfo=timezone.utc)


class RestoreTests(MaintenanceTestCase):
    def test_restore_needs_an_inactive_memory(self) -> None:
        record = self.save("The NAS is nas01.")
        with self.assertRaisesRegex(MemoryInputError, "already active"):
            self.memory.restore(record.id)
        with self.assertRaisesRegex(MemoryInputError, "no memory"):
            self.memory.restore("k-0000000000")
        self.memory.forget(record.id, reason="wrong")
        self.assertIn("retired (wrong)", self.memory.history())
        self.assertIn("Restored", self.memory.restore(f"[{record.id}]"))
        empty = Store.in_memory()   # closed here: left open, Python 3.14 warns at a random later test
        try:
            self.assertEqual("No memory has been retired or replaced yet.", Memory(empty).history())
        finally:
            empty.close()


class ReviewerTests(MaintenanceTestCase):
    def test_the_review_is_one_sealed_call_with_its_own_schema(self) -> None:
        calls = []
        text = "- [k-0000000001] for review, group text"

        def runner(command, **options):
            calls.append((command, options))
            answer = {"structured_output": {"reviewed_ids": ["k-0000000001"], "findings": [
                {"kind": "snapshot", "keep_id": "", "ids": [], "reason": ""}]}}
            return subprocess.CompletedProcess(command, 0, json.dumps(answer).encode(), b"")

        reviewer = ClaudeCliReviewer(ClaudeCliExtractor(Path("claude.exe"), runner=runner))
        self.assertEqual(1, len(reviewer.review(text).findings))
        command, options = calls[0]
        self.assertIn('"findings"', command[command.index("--json-schema") + 1])
        self.assertEqual(REVIEW_PROMPT, command[command.index("--system-prompt") + 1])
        self.assertEqual(text.encode(), options["input"])
        self.assertIn("--safe-mode", command)

    def test_a_partial_answer_credits_only_named_targets_and_retries_the_rest(self) -> None:
        from knowitall2.learning.maintenance import member_key

        records = [self.save(text) for text in ("The NAS is nas01.", "The router is rtr01.")]

        class PartialEngine:
            def run(self, text, *, schema, system_prompt):
                return {"reviewed_ids": [records[0].id],
                        "findings": [{"kind": "snapshot", "ids": [records[1].id], "reason": "Temporary"}]}

        report = self.run_maintenance(ClaudeCliReviewer(PartialEngine()))
        self.assertEqual((0, 1), (report.failed, report.partial))
        self.assertEqual({member_key(records[0])}, report.completed_versions)
        self.assertNotIn(member_key(records[1]), self.store.reviewed([member_key(records[1])]))
        self.assertEqual("active", self.status(records[1].id))
        self.assertEqual([[records[1].id]], [[record.id for record in batch.members]
                                           for batch, status in plan(self.memory) if status == "review"])

    def test_a_response_naming_an_unknown_target_gives_no_credit(self) -> None:
        records = [self.save(text) for text in ("The NAS is nas01.", "The router is rtr01.")]

        class InvalidEngine:
            def run(self, text, *, schema, system_prompt):
                return {"reviewed_ids": [records[0].id, "k-0000000000"], "findings": []}

        report = self.run_maintenance(ClaudeCliReviewer(InvalidEngine()))
        self.assertEqual(1, report.failed)
        self.assertEqual(set(), report.completed_versions)

    def test_an_answer_that_checks_nothing_is_charged_once_and_not_retried_in_a_loop(self) -> None:
        # The shape a synthetic replay's engine gave on purpose (2026-11-29), which filled the real problem log
        # with "invalid review target IDs": each such answer costs one call of the day's budget, the group is not
        # asked again in the same run, retries narrow, and its targets stop after MAX_FAILURES failed runs.
        from knowitall2.learning.state import MAX_FAILURES

        records = [self.save(text) for text in ("The NAS is nas01.", "The router is rtr01.")]

        class EmptyEngine:
            calls = 0

            def run(self, text, *, schema, system_prompt):
                EmptyEngine.calls += 1
                return {"reviewed_ids": [], "findings": []}

        problems = []
        with mock.patch("knowitall2.learning.maintenance.journal.problem",
                        side_effect=lambda source, message, **_: problems.append(message)):
            first = self.run_maintenance(ClaudeCliReviewer(EmptyEngine()), budget=8)
            self.assertEqual((1, 1, 1), (EmptyEngine.calls, first.calls, first.failed))
            for _ in range(MAX_FAILURES + 2):
                self.run_maintenance(ClaudeCliReviewer(EmptyEngine()), budget=8)
        self.assertTrue(all("invalid review target IDs" in message for message in problems))
        self.assertEqual(EmptyEngine.calls, len(problems))
        # One record per call after the second failure, and none once each has failed MAX_FAILURES times.
        self.assertLessEqual(EmptyEngine.calls, 1 + len(records) * (MAX_FAILURES - 1))
        self.assertEqual({"gave up"}, {status for _, status in plan(self.memory)
                                       if status not in ("unchanged", "waiting")})
        self.assertEqual(["active", "active"], [self.status(record.id) for record in records])

    def test_a_finding_dropped_with_an_unchecked_target_gives_its_partner_no_receipt(self) -> None:
        from knowitall2.learning.maintenance import OMITTED_SCOPE, _failed_key, member_key

        old = self.save("The NAS address is 10.0.0.5.")
        new = self.save("The NAS address is 10.0.0.6.")
        other = self.save("The router uses DHCP.")

        class LinkedEngine:
            def run(self, text, *, schema, system_prompt):
                # Checks old and other but not new, then links old to the unchecked new record.
                return {"reviewed_ids": [old.id, other.id],
                        "findings": [{"kind": "outdated", "ids": [old.id], "keep_id": new.id, "reason": "Moved"}]}

        report = self.run_maintenance(ClaudeCliReviewer(LinkedEngine()))
        self.assertEqual(1, report.partial)
        self.assertEqual({member_key(other)}, report.completed_versions)
        self.assertEqual({}, self.store.reviewed([member_key(old), member_key(new)]))
        self.assertEqual("active", self.status(old.id))
        for record in (old, new):
            self.assertEqual(OMITTED_SCOPE, self.store.review(_failed_key(record))["scope_key"])

    def test_a_finding_naming_an_unknown_record_gives_its_target_no_receipt(self) -> None:
        from knowitall2.learning.maintenance import member_key

        named = self.save("The NAS is nas01.")
        other = self.save("The router is rtr01.")

        class UnknownKeeper:
            def run(self, text, *, schema, system_prompt):
                return {"reviewed_ids": [named.id, other.id],
                        "findings": [{"kind": "duplicate", "ids": [named.id], "keep_id": "k-0000000000",
                                      "reason": "Same"}]}

        report = self.run_maintenance(ClaudeCliReviewer(UnknownKeeper()))
        self.assertEqual({member_key(other)}, report.completed_versions)
        self.assertNotIn(member_key(named), self.store.reviewed([member_key(named)]))

    def test_a_finding_skipped_after_an_earlier_change_withholds_its_surviving_target(self) -> None:
        from knowitall2.learning.maintenance import OMITTED_SCOPE, _failed_key, member_key

        kept = self.save("The NAS is nas01 in rack 2.")
        temporary = self.save("The NAS sync job is running right now.")
        other = self.save("The router is rtr01.")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "snapshot", "keep_id": "", "ids": [temporary.id], "reason": "Temporary"},
            {"kind": "duplicate", "keep_id": temporary.id, "ids": [kept.id], "reason": "Same"},
        ]]))
        self.assertEqual({"retired snapshot": 1, "skipped (already changed)": 1}, dict(report.changes))
        self.assertEqual({member_key(temporary), member_key(other)}, report.completed_versions)
        self.assertEqual({member_key(other)}, set(self.store.reviewed([member_key(kept), member_key(other)])))
        self.assertEqual(OMITTED_SCOPE, self.store.review(_failed_key(kept))["scope_key"])
        self.assertEqual(1, report.partial)

    def test_a_malformed_finding_withholds_only_the_target_it_names(self) -> None:
        from knowitall2.learning.maintenance import member_key

        named = self.save("The NAS is nas01.")
        other = self.save("The router is rtr01.")
        report = self.run_maintenance(FakeReviewer([[
            {"kind": "gossip", "keep_id": "", "ids": [named.id], "reason": "?"}]]))
        self.assertEqual({member_key(other)}, report.completed_versions)
        self.assertEqual({member_key(other)}, set(self.store.reviewed([member_key(named), member_key(other)])))

    def test_a_finding_that_names_nothing_shown_settles_no_target(self) -> None:
        records = [self.save(text) for text in ("The NAS is nas01.", "The router is rtr01.")]
        for finding in ({"kind": "snapshot", "keep_id": "", "ids": [], "reason": ""},
                        {"kind": "conflict", "keep_id": "", "ids": ["k-0000000000", "k-0000000009"], "reason": ""}):
            with self.subTest(finding=finding):
                report = self.run_maintenance(FakeReviewer([[finding]]))
                self.assertEqual(set(), report.completed_versions)
                self.assertEqual(1, report.partial)

    def test_an_unreadable_findings_list_settles_no_target(self) -> None:
        records = [self.save(text) for text in ("The NAS is nas01.", "The router is rtr01.")]

        class Garbled:
            def run(self, text, *, schema, system_prompt):
                return {"reviewed_ids": [record.id for record in records], "findings": ["the NAS is a duplicate"]}

        report = self.run_maintenance(ClaudeCliReviewer(Garbled()))
        self.assertEqual(set(), report.completed_versions)
        self.assertEqual(1, report.changes["rejected (unreadable findings)"])

    def test_outdated_evidence_settles_its_target_only_when_a_recheck_covers_it(self) -> None:
        from knowitall2.learning.maintenance import mark_reviewed, member_key

        old = self.save("The project NAS nas01 SMB listener uses port 1445.", source="observed")
        mark_reviewed(self.memory, [old])
        self.clock.value = "2026-09-29T12:00:00Z"
        new = self.save("The project NAS nas01 SMB listener uses port 445.", source="observed")
        finding = {"kind": "outdated", "keep_id": new.id, "ids": [old.id], "reason": "New configured port"}
        with mock.patch("knowitall2.learning.maintenance.queue_recheck", return_value=False):
            refused = self.run_maintenance(FakeReviewer([[finding]]))
        self.assertEqual({"not queued (evidence could not be rechecked)": 1}, dict(refused.changes))
        self.assertNotIn(member_key(new), self.store.reviewed([member_key(new)]))
        queued = self.run_maintenance(FakeReviewer([[finding]]))
        self.assertEqual({"queued (evidence needs review)": 1}, dict(queued.changes))
        self.assertIn(member_key(new), self.store.reviewed([member_key(new)]))

    def test_a_restored_request_for_a_finished_pair_asks_for_no_review(self) -> None:
        from knowitall2.learning.maintenance import (
            REQUESTED_SCOPE, _requested_key, mark_reviewed, member_key, queue_recheck, recall_rechecks,
        )

        old = self.save("The NAS listener uses port 1445.", source="observed")
        mark_reviewed(self.memory, [old])
        self.clock.value = "2026-09-29T12:00:00Z"
        new = self.save("The NAS listener uses port 445 since the change.", source="observed")
        mark_reviewed(self.memory, [new])
        self.assertTrue(queue_recheck(self.memory, old, new))
        request = dict(self.store.review(_requested_key(old)))
        finished = self.run_maintenance(FakeReviewer([[]]))
        self.assertEqual({member_key(old)}, finished.completed_versions)
        self.assertIsNone(self.store.review(_requested_key(old)))
        # A computer that was behind gets the request row back from the server (a refused delete).
        self.store.record_review(_requested_key(old), scope_key=request["scope_key"], outcome="reviewed",
                                 now=request["reviewed_at"])
        self.assertTrue(request["scope_key"].startswith(REQUESTED_SCOPE))
        self.assertEqual([], [group for group, status in plan(self.memory) if group.review_class == "requested"])
        self.assertEqual([], recall_rechecks(self.memory, [self.store.get(old.id)]))

    def test_malformed_finding_fields_are_refused_without_crashing_and_settle_nothing_they_name(self) -> None:
        from knowitall2.learning.maintenance import member_key

        first = self.save("The NAS is nas01.")
        second = self.save("The NAS hostname is nas01.")
        other = self.save("The router is rtr01.")
        unplaceable = self.run_maintenance(FakeReviewer([[{"kind": "snapshot", "ids": 1, "keep_id": "", "reason": ""}]]))
        self.assertEqual(1, unplaceable.changes["rejected (ids)"])
        self.assertEqual(set(), unplaceable.completed_versions)
        self.clock.value = "2026-09-28T12:00:00Z"
        empty_combine = self.run_maintenance(FakeReviewer([[
            {"kind": "combine", "ids": [first.id, second.id], "keep_id": "", "text": " ", "reason": "Same"}]]))
        self.assertEqual({member_key(other)}, empty_combine.completed_versions)
        self.assertEqual(["active", "active"], [self.status(first.id), self.status(second.id)])

    def test_a_restored_finished_request_does_not_block_or_cover_a_new_comparator(self) -> None:
        from knowitall2.learning.maintenance import _hand_off, _requested_key, mark_reviewed, queue_recheck

        target = self.save("The NAS listener uses port 1445.", source="observed")
        self.clock.value = "2026-09-28T12:00:00Z"
        middle = self.save("The NAS listener uses port 2445 for now.", source="observed")
        self.clock.value = "2026-09-29T12:00:00Z"
        newest = self.save("The NAS listener uses port 445 since the change.", source="observed")
        mark_reviewed(self.memory, [target, middle, newest])
        self.assertTrue(queue_recheck(self.memory, target, newest))
        request = dict(self.store.review(_requested_key(target)))
        self.run_maintenance(FakeReviewer([[]]))
        self.store.record_review(_requested_key(target), scope_key=request["scope_key"], outcome="reviewed",
                                 now=request["reviewed_at"])  # restored by sync after the pair finished
        # The stale request against the newer record neither refuses nor stands in for this one.
        self.assertTrue(_hand_off(self.memory, target, middle))
        self.assertIn(middle.id, self.store.review(_requested_key(target))["scope_key"])

    def test_an_exhausted_request_covers_no_new_finding(self) -> None:
        from knowitall2.learning.maintenance import (
            OMITTED_SCOPE, _failed_key, _hand_off, _requested_key, mark_reviewed, queue_recheck,
        )

        target = self.save("The NAS listener uses port 1445.", source="observed")
        self.clock.value = "2026-09-28T12:00:00Z"
        middle = self.save("The NAS listener uses port 2445 for now.", source="observed")
        self.clock.value = "2026-09-29T12:00:00Z"
        newest = self.save("The NAS listener uses port 445 since the change.", source="observed")
        mark_reviewed(self.memory, [target, middle, newest])
        self.assertTrue(queue_recheck(self.memory, target, newest))
        scope = self.store.review(_requested_key(target))["scope_key"]
        self.assertTrue(_hand_off(self.memory, target, middle))  # covered by the newer pending request
        for _ in range(3):
            self.store.record_review(_failed_key(target, scope), scope_key=OMITTED_SCOPE, outcome="failed",
                                     now=self.clock())
        self.assertFalse(_hand_off(self.memory, target, middle))
        self.assertEqual({"gave up"}, {status for group, status in plan(self.memory)
                                       if group.review_class == "requested"})

    def test_a_stray_keeper_on_a_kind_without_one_is_ignored(self) -> None:
        from knowitall2.learning.maintenance import parse_finding

        finding, named, _ = parse_finding({"kind": "conflict", "ids": ["k-0000000001", "k-0000000002"],
                                           "keep_id": "k-0000000003", "reason": ""})
        self.assertEqual("", finding["keep_id"])
        self.assertEqual({"k-0000000001", "k-0000000002"}, named)

    def test_an_old_failure_count_does_not_end_a_new_recheck(self) -> None:
        from knowitall2.learning.maintenance import (
            OMITTED_SCOPE, _failed_key, mark_reviewed, member_key, queue_recheck,
        )

        target = self.save("The NAS listener uses port 1445.", source="observed")
        self.clock.value = "2026-09-29T12:00:00Z"
        newer = self.save("The NAS listener uses port 445 since the change.", source="observed")
        mark_reviewed(self.memory, [target, newer])
        self.assertTrue(queue_recheck(self.memory, target, newer))
        for _ in range(3):  # an exhausted first-review count, as a stale copy from another computer
            self.store.record_review(_failed_key(target), scope_key=OMITTED_SCOPE, outcome="failed",
                                     now=self.clock())
        statuses = {status for group, status in plan(self.memory) if group.review_class == "requested"}
        self.assertEqual({"review"}, statuses)
        self.assertEqual({member_key(target)}, self.run_maintenance(FakeReviewer([[]])).completed_versions)

    def test_pruning_keeps_a_receipt_refreshed_after_it_was_selected(self) -> None:
        self.store.record_review("member:k-0000000001:old", scope_key="member:global", outcome="reviewed",
                                 now="2025-01-01T00:00:00Z")
        connection = self.store._connection

        class RefreshAfterSelect:
            def execute(self, sql, *arguments):
                result = connection.execute(sql, *arguments)
                if sql.startswith("SELECT fingerprint FROM reviews"):
                    rows = result.fetchall()
                    connection.execute("UPDATE reviews SET reviewed_at = '2026-09-27T12:00:00Z'")
                    return mock.Mock(fetchall=lambda: rows)
                return result

            def __getattr__(self, name):
                return getattr(connection, name)

        with mock.patch.object(self.store, "_connection", RefreshAfterSelect()):
            self.store.prune_reviews(before="2026-01-01T00:00:00Z", keep={"unrelated"})
        self.assertIsNotNone(self.store.review("member:k-0000000001:old"))

    def test_an_omitted_target_retries_normally_once_then_isolated(self) -> None:
        from knowitall2.learning.maintenance import OMITTED_SCOPE, _failed_key

        missing = self.save("The NAS uses SMB.")
        other = self.save("The router uses DHCP.")
        for step in (1, 2):
            self.store.record_review(_failed_key(missing), scope_key=OMITTED_SCOPE,
                                     outcome="failed", now=self.clock())
            [batch] = [group for group, status in plan(self.memory) if status == "review"
                       and any(row.id == missing.id for row in group.members)]
            expected = {missing.id, other.id} if step == 1 else {missing.id}
            self.assertEqual(expected, {row.id for row in batch.members})


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name) / "home"
        self.environment = mock.patch.dict(
            os.environ,
            {"KNOWITALL2_HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(Path(self.temporary.name) / "claude"),
             "CODEX_HOME": str(Path(self.temporary.name) / "codex")},
        )
        self.environment.start()

    def tearDown(self) -> None:
        self.environment.stop()
        self.temporary.cleanup()

    def run_cli(self, *arguments: str) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = main(list(arguments))
        return code, output.getvalue()

    def test_maintain_restore_history_and_stats(self) -> None:
        self.run_cli("remember", "The NAS is nas01.", "--source", "inferred")
        self.run_cli("remember", "The router is rtr01.", "--source", "inferred")
        code, output = self.run_cli("maintain")
        self.assertIn("Learning is off", output)
        code, output = self.run_cli("maintain", "--dry-run")
        self.assertEqual(0, code)
        self.assertIn("- global: 2 memories, review", output)
        code, output = self.run_cli("history")
        self.assertIn("No memory has been retired", output)
        code, output = self.run_cli("stats")
        self.assertIn("Maintenance: 0 memories merged or retired in the last 30 days; last review never", output)

    def test_stats_shows_when_maintenance_last_reviewed_and_not_when_commands_were_noted(self) -> None:
        # 2026-10-11: stats showed the command-tagging pass of that morning; maintenance last reviewed on 09-28.
        from knowitall2 import journal
        from knowitall2.paths import database_path

        self.run_cli("remember", "The NAS is nas01.", "--source", "inferred")
        store = Store.open(database_path())
        try:
            journal.record(store, "learning", "run", details={"maintenance": {"calls": 2, "groups": {"review": 3}}},
                           at="2026-09-28T19:18:27Z")
            journal.record(store, "learning", "run", details={"maintenance": {"calls": 0, "groups": {"review": 9}}},
                           at="2026-10-11T05:00:00Z")
            store.record_review("f" * 64, scope_key="commands", outcome="reviewed", now="2026-10-11T04:45:09Z")
        finally:
            store.close()
        code, output = self.run_cli("stats")
        self.assertIn("last review 2026-09-28 19:18 UTC", output)

    def test_learning_runs_maintenance_with_the_budget_left(self) -> None:
        self.run_cli("remember", "The NAS is nas01.", "--source", "inferred")
        self.run_cli("remember", "The router is rtr01.", "--source", "inferred")
        with mock.patch("knowitall2.learning.command.find_claude_cli", return_value=Path("claude.exe")), \
                mock.patch("knowitall2.learning.command.find_codex_cli", return_value=None):
            self.run_cli("learn", "--enable")
        reviewer = FakeReviewer([[]])
        with mock.patch("knowitall2.learning.command.find_claude_cli", return_value=Path("claude.exe")), \
                mock.patch("knowitall2.learning.command.EngineReviewer", return_value=reviewer):
            code, output = self.run_cli("learn")
        self.assertEqual(0, code)
        self.assertIn("Maintenance: 1 group(s) of related memories: review 1.", output)
        self.assertIn("Review calls: 1.", output)
        self.assertEqual(1, len(reviewer.texts))

    def test_a_request_made_while_maintenance_runs_starts_the_learner_when_it_ends(self) -> None:
        self.run_cli("remember", "The NAS is nas01.", "--source", "inferred")
        self.run_cli("remember", "The router is rtr01.", "--source", "inferred")
        with mock.patch("knowitall2.learning.command.find_claude_cli", return_value=Path("claude.exe")), \
                mock.patch("knowitall2.learning.command.find_codex_cli", return_value=None):
            self.run_cli("learn", "--enable")
        test = self

        class CommitMeanwhile(FakeReviewer):
            def review(self, text):
                # A turn ends with a commit: its hook finds the lock taken and leaves the request waiting.
                test.assertTrue(RunLock().busy())
                moments.request(transcript=str(test.home / "session.jsonl"), session_id="s1", agent="claude-code",
                                cwd=str(test.home), reason="commit", detail="abc1234")
                return super().review(text)

        reviewer = CommitMeanwhile([[]])
        launches = []

        def start(**options) -> bool:
            launches.append((options, RunLock().busy()))
            return True

        with mock.patch("knowitall2.learning.command.find_claude_cli", return_value=Path("claude.exe")), \
                mock.patch("knowitall2.learning.command.EngineReviewer", return_value=reviewer), \
                mock.patch("knowitall2.hooks.maybe_start_learner", side_effect=start):
            code, output = self.run_cli("maintain")
        self.assertEqual(0, code)
        self.assertEqual(1, len(reviewer.texts))
        self.assertEqual([({"requests": True}, False)], launches)  # started once the lock was free

    def enable_learning(self) -> None:
        self.run_cli("remember", "The NAS is nas01.", "--source", "inferred")
        self.run_cli("remember", "The router is rtr01.", "--source", "inferred")
        with mock.patch("knowitall2.learning.command.find_claude_cli", return_value=Path("claude.exe")), \
                mock.patch("knowitall2.learning.command.find_codex_cli", return_value=None):
            self.run_cli("learn", "--enable")

    @staticmethod
    def calls_made(count: int, origin: str) -> None:
        from datetime import datetime, timedelta, timezone

        state = LearnerState()
        moment = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        state.calls.extend({"at": moment, "session": f"s-{number}", "outcome": "ok", "origin": origin}
                           for number in range(count))
        state.save()

    def run_with_reviewer(self, *arguments: str, reviewer) -> str:
        with mock.patch("knowitall2.learning.command.find_claude_cli", return_value=Path("claude.exe")), \
                mock.patch("knowitall2.learning.command.EngineReviewer", return_value=reviewer):
            code, output = self.run_cli(*arguments)
        self.assertEqual(0, code)
        return output

    def test_a_day_of_work_learning_still_leaves_maintenance_its_calls(self) -> None:
        # 2026-10-11: learning from the user's work used up the day's 60 calls, and maintenance made none in 13 days.
        self.enable_learning()
        self.calls_made(60, "work")
        output = self.run_with_reviewer("learn", reviewer=FakeReviewer([[]]))
        self.assertIn("Review calls: 1.", output)

    def test_background_maintenance_stops_at_its_own_daily_allowance(self) -> None:
        self.enable_learning()
        self.calls_made(8, "maintenance")
        output = self.run_with_reviewer("learn", reviewer=FakeReviewer([]))
        self.assertIn("Review calls: 0; groups deferred by the budget: 1.", output)

    def test_zero_maintenance_allowance_skips_background_writes_and_still_catalogs(self) -> None:
        from knowitall2.learning import command
        from knowitall2.learning.cataloguer import CatalogReport
        from knowitall2.learning.state import load_settings, save_settings

        self.enable_learning()
        settings = load_settings()
        settings.maintenance_calls_per_day = 0
        save_settings(settings)
        with mock.patch.object(command, "maintain") as maintain_step, \
                mock.patch.object(command, "retire_old_status") as expiry, \
                mock.patch.object(command, "run_catalog", return_value=CatalogReport(blocked="fixture")) as catalog:
            self.run_with_reviewer("learn", reviewer=FakeReviewer([]))
        maintain_step.assert_not_called()
        expiry.assert_not_called()
        catalog.assert_called_once()

    def test_maintain_is_not_held_back_by_the_day_and_leaves_the_background_allowance(self) -> None:
        self.enable_learning()
        self.calls_made(60, "work")
        self.calls_made(8, "maintenance")
        output = self.run_with_reviewer("maintain", reviewer=FakeReviewer([[]]))
        self.assertIn("Review calls: 1.", output)
        self.assertEqual("user", LearnerState().calls[-1].get("origin"))

    def test_maintain_takes_as_many_calls_as_the_user_allows(self) -> None:
        # Catching up on 181 waiting groups should not need 19 runs of 10 calls.
        from knowitall2.learning import command
        from knowitall2.learning.maintenance import MaintenanceReport

        self.enable_learning()
        budgets = []

        def review(**keywords):
            budgets.append(keywords["budget"])
            return MaintenanceReport()

        with mock.patch.object(command, "maintain", side_effect=review):
            self.run_with_reviewer("maintain", "--max-calls", "40", reviewer=FakeReviewer([]))
            self.run_with_reviewer("maintain", reviewer=FakeReviewer([]))
        self.assertEqual([40, 10], budgets)

    def test_manual_maintenance_can_use_the_background_allowance(self) -> None:
        self.enable_learning()
        self.calls_made(7, "maintenance")
        output = self.run_with_reviewer("maintain", "--within-daily-limit", "--max-calls", "4",
                                        reviewer=FakeReviewer([[]]))
        self.assertIn("Review calls: 1.", output)
        self.assertEqual("maintenance", LearnerState().calls[-1].get("origin"))
        output = self.run_with_reviewer("maintain", "--within-daily-limit", reviewer=FakeReviewer([]))
        self.assertIn("No review calls were started.", output)

    def test_reserve_is_opt_in_host_bound_and_separate_from_ordinary_calls(self) -> None:
        import socket
        from dataclasses import replace
        from knowitall2.learning.state import MAINTENANCE_RESERVE, load_settings, save_settings

        self.enable_learning()
        self.calls_made(8, "maintenance")
        no_calls = FakeReviewer([])
        self.assertIn("No maintenance reserve", self.run_with_reviewer("maintain", "--reserve", reviewer=no_calls))
        settings = replace(load_settings(), maintenance_reserve_owner="other-computer",
                           maintenance_reserve_calls_per_day=3, maintenance_reserve_calls_per_week=1)
        save_settings(settings)
        self.assertIn("No maintenance reserve", self.run_with_reviewer("maintain", "--reserve", reviewer=no_calls))
        save_settings(replace(settings, maintenance_reserve_owner=socket.gethostname().upper()))
        output = self.run_with_reviewer("maintain", "--reserve", reviewer=FakeReviewer([[]]))
        self.assertIn("Review calls: 1.", output)
        origins = [call.get("origin") for call in LearnerState().calls]
        self.assertEqual(8, origins.count("maintenance"))
        self.assertEqual(1, origins.count(MAINTENANCE_RESERVE))
        self.assertIn("No maintenance reserve", self.run_with_reviewer("maintain", "--reserve", reviewer=no_calls))
        self.assertFalse(no_calls.texts)

    def test_a_finding_the_gates_leave_alone_is_kept_in_the_journal(self) -> None:
        from knowitall2.paths import database_path

        self.enable_learning()
        store = Store.open(database_path())
        try:
            first, second = (record.id for record in store.list_active(project_id=None, scope="global", limit=5))
        finally:
            store.close()
        finding = {"kind": "duplicate", "keep_id": first, "ids": [second], "reason": "Both are hosts."}
        output = self.run_with_reviewer("maintain", reviewer=FakeReviewer([[finding]]))
        self.assertIn("kept (not the same statement) 1", output)
        store = Store.open(database_path())
        try:
            [event] = store.events(kinds=["maintenance"])
        finally:
            store.close()
        self.assertEqual([f"duplicate [{second}] of [{first}] left alone: not the same statement "
                          "(the model said: Both are hosts.)"], event["details"]["left_alone"])

    def test_what_the_user_asks_the_catalog_for_waits_for_no_limit_and_leaves_the_allowance(self) -> None:
        from knowitall2.learning.cataloguer import FILE_PROMPT

        self.enable_learning()
        self.run_cli("remember", "The deploy script hangs unless --no-prompt is passed; always pass it.", "--kind",
                     "lesson")
        self.calls_made(60, "work")
        self.calls_made(2, "catalog")
        self.calls_made(2, "commands")
        prompts = []

        class Engine:
            def run(self, text, *, schema, system_prompt):
                prompts.append(system_prompt)
                return {"notes": []} if system_prompt == FILE_PROMPT else {"lessons": []}

        with mock.patch("knowitall2.learning.command.build_engine", return_value=Engine()):
            self.assertEqual(0, self.run_cli("catalog", "--commands", "3")[0])
            self.assertEqual(0, self.run_cli("catalog")[0])
        self.assertEqual(2, len(prompts))
        self.assertEqual(["user", "user"], [call.get("origin") for call in LearnerState().calls[64:]])

    def test_the_catalog_follows_maintenance_only_while_this_computer_keeps_its_turn(self) -> None:
        from knowitall2.learning.cataloguer import CatalogReport

        self.run_cli("remember", "The NAS is nas01.", "--source", "inferred")
        with mock.patch("knowitall2.learning.command.find_claude_cli", return_value=Path("claude.exe")), \
                mock.patch("knowitall2.learning.command.find_codex_cli", return_value=None):
            self.run_cli("learn", "--enable")
        for renewed, filed in ((False, 0), (True, 1)):
            with self.subTest(renewed=renewed), \
                    mock.patch("knowitall2.learning.command.find_claude_cli", return_value=Path("claude.exe")), \
                    mock.patch("knowitall2.learning.command.EngineReviewer", return_value=FakeReviewer([[]])), \
                    mock.patch("knowitall2.learning.command.renew_maintenance_turn", return_value=renewed) as renew, \
                    mock.patch("knowitall2.learning.command.run_catalog", return_value=CatalogReport()) as catalog:
                self.assertEqual(0, self.run_cli("learn")[0])
                renew.assert_called_once_with()
                self.assertEqual(filed, catalog.call_count)


if __name__ == "__main__":
    unittest.main()
