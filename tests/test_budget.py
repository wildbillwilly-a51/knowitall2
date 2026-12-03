"""Budget charges survive a run that stops midway (Codex design review, 2026-12-02).

A run charged its calls to ``LearnerState.calls`` and saved them when it ended: a crash or restart midway lost them,
and the next run spent the day's allowance again. Each budgeted call is now reserved at the call boundary before it
starts (``budget``), and the budgets count reservations beside the learner's own entries, once per call.
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from unittest import mock

import _support  # noqa: F401  (sets up the source path and a test home)
from test_ledger import BLOCKED, CONTENT, HomeCase, envelope
from knowitall2.learning import budget, ledger
from knowitall2.learning.extractor import ExtractionError, OUTPUT_SCHEMA
from knowitall2.learning.state import LearnerState, record_other_call

HOUR_AGO = lambda: datetime.now(timezone.utc) - timedelta(hours=1)   # noqa: E731


class BudgetTests(HomeCase):
    def answered(self, command, **kwargs):
        return subprocess.CompletedProcess(command, 0, envelope(), b"")

    def call(self, runner, origin="maintenance"):
        engine = self.engine(runner)
        with ledger.context(purpose="maintenance", origin=origin):
            engine.run("x", schema=OUTPUT_SCHEMA, system_prompt="test")
        return engine

    def test_a_run_stopped_during_a_call_still_counts_it(self) -> None:
        seen = []

        def killed(command, **kwargs):
            # What the next run finds if this process is stopped now: the call is already counted.
            seen.append(LearnerState().calls_since(HOUR_AGO(), origins=("maintenance",)))
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.call(killed)
        self.assertEqual([1], seen)
        # Interrupted after the engine may have run, it stays counted.
        self.assertEqual(1, LearnerState().calls_since(HOUR_AGO(), origins=("maintenance",)))

    def test_a_run_stopped_after_a_call_ended_still_counts_it(self) -> None:
        self.call(self.answered)   # charged at the boundary; the learner's state was never saved
        state = LearnerState()
        self.assertEqual([], state.calls)
        self.assertEqual(1, state.calls_since(HOUR_AGO(), origins=("maintenance",)))
        self.assertEqual(0, state.calls_since(HOUR_AGO(), origins=("catalog",)))

    def test_a_call_counts_once_when_the_run_also_records_it(self) -> None:
        engine = self.call(self.answered)
        state = LearnerState()
        state.record_call(at=datetime.now(timezone.utc), session="maintenance", outcome="ok", origin="maintenance",
                          attempt=engine.last_attempt)
        state.save()
        self.assertEqual(1, LearnerState().calls_since(HOUR_AGO(), origins=("maintenance",)))

    def test_calls_that_do_not_count_are_cleared(self) -> None:
        for failure, counts in ((CONTENT, 1), (BLOCKED, 0)):
            with self.subTest(failure().category):
                before = LearnerState().calls_since(HOUR_AGO(), origins=("maintenance",))

                def fails(command, **kwargs):
                    raise failure()

                with self.assertRaises(ExtractionError):
                    self.call(fails)
                self.assertEqual(counts, LearnerState().calls_since(HOUR_AGO(), origins=("maintenance",)) - before)

    def test_a_call_refused_before_launch_is_never_reserved(self) -> None:
        def never(command, **kwargs):
            raise AssertionError("the engine must not start")

        engine = self.engine(never)
        with mock.patch("knowitall2.learning.availability.before_call",
                        side_effect=ExtractionError("paused", blocking=True, category="cooldown", attempted=False)):
            with ledger.context(origin="maintenance"), self.assertRaises(ExtractionError):
                engine.run("x", schema=OUTPUT_SCHEMA, system_prompt="test")
        self.assertEqual([], budget.counted())

    def test_a_call_that_cannot_be_reserved_is_not_made(self) -> None:
        ran = []
        with mock.patch.object(budget, "reserve", side_effect=budget.ReservationFailed("disk full")):
            with self.assertRaises(ExtractionError) as refused:
                self.call(lambda command, **kwargs: ran.append(1) or self.answered(command))
        self.assertEqual(([], "budget", True, False),
                         (ran, refused.exception.category, refused.exception.blocking, refused.exception.attempted))

    def test_spending_that_cannot_be_read_counts_as_all_spent(self) -> None:
        from knowitall2.learning.state import BUDGET_UNKNOWN

        self.call(self.answered)
        with mock.patch.object(budget, "_open", side_effect=budget.sqlite3.OperationalError("database is locked")):
            self.assertEqual(BUDGET_UNKNOWN, LearnerState().calls_since(HOUR_AGO(), origins=("maintenance",)))

    def test_a_budget_failure_stops_learning_instead_of_trying_the_other_engine(self) -> None:
        from knowitall2.learning.learner import LearnReport, _engine_blocked

        engines = mock.Mock()
        engines.all_blocked.return_value = False
        refused = ExtractionError("not counted", blocking=True, category="budget", attempted=False)
        self.assertFalse(_engine_blocked(engines, mock.Mock(name="claude"), refused, LearnReport()))
        engines.block.assert_not_called()

    def test_the_users_calls_are_not_reserved_and_count_once(self) -> None:
        engine = self.call(self.answered, origin="user")
        self.assertEqual([], budget.counted())
        record_other_call("lookup", attempt=engine.last_attempt)
        self.assertEqual(1, LearnerState().calls_since(HOUR_AGO(), origins=("user",)))


if __name__ == "__main__":
    import unittest

    unittest.main()
