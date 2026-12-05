"""Budget reservations: each budgeted model call is charged durably before it starts (Codex design review, 2026-12-02).

Budgets count ``LearnerState.calls``, which the learner saves when a run ends: a run stopped midway (a crash, a
restart, a killed process) lost every charge it had made, and the next run spent the day's allowance again. Now
the call boundary (``availability.guarded``) reserves the call here, in one small SQLite file per computer, before
the engine starts, and settles the reservation when the call ends: charged by the rule every budget uses
(``state.chargeable``), or cleared when the call does not count (refused before launch, an engine unavailable).
A reservation still pending counts at once: the model may have run. ``LearnerState.calls_since`` counts these
beside its own entries, once per call (by its ledger id), so a call is never counted twice.

The file is this computer's alone (``learner/budget.db``), outside the memory store, so a store copied or put back
never carries another computer's charges: allowances are each computer's, not a meter shared with the others or
the provider's own usage limit. Calls the user started (origin "user") count elsewhere and wait for no budget;
they are not reserved.

An attempt is counted from when it was launched, the reservation's time, also once the learner saved its own
entry for it (review finding F6, 2026-12-02). The cap is checked before the reservation, not in its
transaction: budgeted calls are made one at a time, under the learner lock and, for shared upkeep, the
maintenance turn.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..paths import data_home

FILE = "budget.db"
# Budgets look back a day, and the reserve a week; the learner keeps its own entries as long (``CALL_HISTORY_DAYS``).
KEPT_DAYS = 8
TIMEOUT_SECONDS = 5.0


class ReservationFailed(RuntimeError):
    """The reservation could not be written: the call is not made, since it could not be counted."""


class Unreadable(RuntimeError):
    """The reservations could not be read: what was spent is unknown."""


def path(folder: Path | None = None) -> Path:
    return (folder if folder is not None else data_home() / "learner") / FILE


def _open(file: Path) -> sqlite3.Connection:
    file.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(file), timeout=TIMEOUT_SECONDS, isolation_level=None)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS reservations (attempt TEXT PRIMARY KEY, origin TEXT NOT NULL, at TEXT NOT NULL, "
        "state TEXT NOT NULL CHECK (state IN ('pending', 'charged', 'cleared')))"
    )
    return connection


def reserve(attempt: str, origin: str, *, at: datetime | None = None, folder: Path | None = None) -> None:
    """Charge the call ``attempt`` to ``origin``'s budget before it starts; raises ``ReservationFailed``."""

    moment = at or datetime.now(timezone.utc)
    try:
        with closing(_open(path(folder))) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM reservations WHERE at < ?",
                               ((moment - timedelta(days=KEPT_DAYS)).isoformat(),))
            connection.execute("INSERT OR IGNORE INTO reservations (attempt, origin, at, state) "
                               "VALUES (?, ?, ?, 'pending')", (attempt, origin, moment.isoformat()))
            connection.execute("COMMIT")
    except (OSError, sqlite3.Error) as exc:
        raise ReservationFailed(str(exc)) from None


def settle(attempt: str | None, *, charged: bool, folder: Path | None = None) -> None:
    """How the call ended: charged, or cleared when it does not count. A failure to write leaves it pending,
    which counts: the safe side."""

    if not attempt:
        return
    try:
        with closing(_open(path(folder))) as connection:
            connection.execute("UPDATE reservations SET state = ? WHERE attempt = ? AND state = 'pending'",
                               ("charged" if charged else "cleared", attempt))
    except (OSError, sqlite3.Error):
        pass


def counted(folder: Path | None = None) -> list[dict[str, Any]]:
    """The reservations that count (pending or charged), each as a budget entry: at, origin, attempt. Raises
    ``Unreadable`` when they cannot be read."""

    file = path(folder)
    if not file.exists():
        return []
    try:
        with closing(_open(file)) as connection:
            rows = connection.execute(
                "SELECT attempt, origin, at FROM reservations WHERE state != 'cleared'").fetchall()
    except (OSError, sqlite3.Error) as exc:
        raise Unreadable(str(exc)) from None
    return [{"attempt": attempt, "origin": origin, "at": at} for attempt, origin, at in rows]
