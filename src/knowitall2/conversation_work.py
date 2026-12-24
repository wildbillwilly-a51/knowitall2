"""The background work of conversation history: read what is new in the agents' logs, and link memories to it.

It runs in the learner's own process, under its own lock and with its own progress, whether learning is on or an
engine is available, and never in a chat's hooks. One pass is bounded in time; what it does not reach waits for the
next. Nothing here raises to its caller: a problem is written to the problems file and the work goes on.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import conversation_delete, conversation_log, conversation_settings, journal
from .conversation_store import WITHHELD, Archive, folder
from .conversations import Source
from .learning import codex_store, transcripts
from .learning.log_identity import same_log
from .learning.state import LockBusy, RunLock, step_aside_for_update
from .store import Store

PASS_SECONDS = 60
LOCK_NAME = "history.lock"
# Learning's outcomes that tie the first memory they name to what the chat said.
_LINKING = ("saved", "saved with a question", "updated", "already known", "said again")
_WAITING_KEPT = 2000


@dataclass
class PassReport:
    read: int = 0
    kept: int = 0
    waiting: int = 0
    unreadable: int = 0
    linked: int = 0
    removed: int = 0


def run(*, seconds: float = PASS_SECONDS, now: datetime | None = None) -> PassReport | None:
    """One bounded pass; None when there is nothing to do or another process is doing it."""

    try:
        if not conversation_settings.active():
            return None
        from .paths import database_path

        with RunLock(folder() / LOCK_NAME), Archive() as archive:
            step_aside_for_update()   # an update replaces the code this pass would use: it waits for the next one
            store = Store.open(database_path())
            try:
                return _pass(archive, store, seconds=seconds, now=now or datetime.now(timezone.utc))
            finally:
                store.close()
    except LockBusy:
        return None
    except Exception as exc:
        journal.problem("conversation history", f"a pass stopped: {type(exc).__name__}: {exc}")
        return None


def _pass(archive: Archive, store: Store, *, seconds: float, now: datetime) -> PassReport:
    settings, report, deadline = conversation_settings.load(), PassReport(), time.monotonic() + seconds
    conversation_delete.finish(archive, store)
    report.removed = archive.tidy(keep_days=settings.keep_days, max_bytes=settings.max_megabytes * 1024 * 1024, now=now,
                                  deadline=deadline)
    if settings.on:
        capture(archive, store, settings, report, deadline=deadline, now=now)
        report.linked = link(archive, store, settings)
        archive.note("last_run", journal.utc_now())
        archive.note("waiting", str(report.waiting))
    return report


def listing() -> list[tuple[float, Path]]:
    """Every chat log of both agents with its file's time, latest first."""

    return sorted([*transcripts.claude_code_listing(), *transcripts.codex_listing(stored=True)],
                  key=lambda item: item[0], reverse=True)


def capture(archive: Archive, store: Store, settings: conversation_settings.ConversationSettings, report: PassReport,
            *, deadline: float, now: datetime, logs: list[tuple[float, Path]] | None = None) -> None:
    cutoff = now - timedelta(days=settings.keep_days)
    started = min((moment for start, _ in settings.periods if (moment := _moment(start))), default=now)
    earliest = cutoff if settings.old_chats else max(cutoff, started)
    projects = _Projects(store)
    limit = settings.max_megabytes * 1024 * 1024
    for modified, path in logs if logs is not None else listing():
        if modified < earliest.timestamp() or _too_old(archive.noted("floor"), modified):
            continue
        try:
            path = _openable(path)
            status = codex_store.status(path)
            before = archive.progress(path)
            if before is not None and (before["state"] == "blocked" or (
                    before["size"], before["modified"], before["terms"]) == (
                    status.st_size, status.st_mtime, settings.terms())):
                continue
            if time.monotonic() >= deadline:
                report.waiting += 1
                continue
            _keep(archive, store, settings, projects, path, status, before, report, cutoff=cutoff, now=now)
        except (OSError, ValueError, sqlite3.DatabaseError) as exc:
            # A log that cannot be read now (no decoder, being moved) keeps its progress and is tried again.
            report.unreadable += 1
            journal.problem("conversation history", f"a {_agent(path)} log could not be kept: {type(exc).__name__}")
            continue
        if archive.bytes_used() > limit:
            report.removed += archive.tidy(keep_days=settings.keep_days, max_bytes=limit, now=now, deadline=deadline)


def _keep(archive: Archive, store: Store, settings, projects: "_Projects", path: Path, status, before,
          report: PassReport, *, cutoff: datetime, now: datetime) -> None:
    reading = conversation_log.read(path, known_end=before["read_to"] if before is not None else 0,
                                    still_asked=lambda session, times:
                                    conversation_delete.still_asked(store, session, times))
    settings = conversation_settings.load()   # it may have been turned off while the log was read
    if not settings.on:
        return
    report.read += 1
    state = archive.keep(reading, size=status.st_size, modified=status.st_mtime, terms=settings.terms(),
                         allowed=settings.allows, projects=projects.of(reading), cutoff=_stamp(cutoff), now=now)
    report.kept += state == "kept"
    if state == "blocked" and reading.excluded:
        conversation_delete.settle_requests(archive, store)


class _Projects:
    """The projects a chat belongs to: its folders', and any other it worked in (``chats.projects_worked_in``)."""

    def __init__(self, store: Store) -> None:
        self.known = store.all_project_paths()
        self._folders: dict[str, str | None] = {}

    def of(self, reading: conversation_log.Reading) -> set[str]:
        from .chats import WORK_CALLS, projects_worked_in

        found = {project for name in reading.folders if (project := self._project(name))}
        found.update(project for project, calls in projects_worked_in(reading.inputs, self.known).items()
                     if calls >= WORK_CALLS)
        return found

    def _project(self, name: str) -> str | None:
        from .identity import identify

        if name not in self._folders:
            try:
                identity = identify(name)
            except (OSError, ValueError):
                identity = None
            self._folders[name] = identity.id if identity is not None else None
        return self._folders[name]


# --- Links from memories to passages ----------------------------------------------------------------------------

def link(archive: Archive, store: Store, settings: conversation_settings.ConversationSettings) -> int:
    """Tie what learning saved to the passage that shows it, from the quote each saved item was accepted with.

    A quote found once in the stretch it was learned from names its passage. Found more than once, or only in what a
    command printed, the quote is kept and the passage is said to be uncertain; none is guessed.
    """

    after = int(archive.noted("linked") or 0)
    latest = store.latest_event()
    if after > latest:
        after = 0   # the memory database was put back from a backup, or replaced
    try:
        waiting = [int(item) for item in json.loads(archive.noted("links_waiting") or "[]")]
    except (ValueError, TypeError):
        waiting = []
    marks = ",".join("?" * len(waiting))
    rows = store.connection.execute(
        "SELECT seq, agent, session, outcome, record_ids, details FROM events WHERE kind = 'candidate' "
        f"AND ((seq > ? AND seq <= ?) OR seq IN ({marks})) ORDER BY seq", (after, latest, *waiting)).fetchall()
    linked, still = 0, []
    for row in rows:
        done = _link_one(archive, row, settings)
        if done is None:
            still.append(int(row["seq"]))
        else:
            linked += done
    archive.note("links_waiting", json.dumps(still[-_WAITING_KEPT:]))
    archive.note("linked", str(latest))
    return linked


def _link_one(archive: Archive, row: sqlite3.Row, settings) -> bool | None:
    """True when linked, False when there is nothing to link, None when the chat was not read that far yet."""

    try:
        details, memories = json.loads(row["details"]), json.loads(row["record_ids"])
        source, quote = details.get("source"), str(details.get("evidence") or "")
        if row["outcome"] not in _LINKING or not memories or not isinstance(source, dict) or not quote.strip():
            return False
        path, start, end = Path(source["path"]), int(source["start"][0]), int(source["end"][0])
        session = str(source["session"])
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return False
    family = Source(_agent(path), session, path.name).family
    logs = [log for log in archive.held_by(family) if same_log(log["path"], path)]
    if not logs:
        # Its log is not among those history reads (it ended before history was turned on): only a log still
        # waiting for a pass can appear later.
        return None if codex_store.exists(path) and int(archive.noted("waiting") or 0) else False
    log = logs[0]
    if log["state"] != "kept":
        return False
    if log["read_to"] < end and codex_store.exists(path):
        return None
    if quote.endswith("..."):
        quote = quote[:-3]
    places = archive.place(family, quote, start, end)
    if not places:
        # Its words are not in a kept passage. They may be quoted only if they could have been kept: not when they
        # were said while history was off, nor when they may come from a passage that was withheld.
        if not settings.allows(details.get("said_at")) or not _kept_in_range(archive, family, start, end):
            return False
    archive.support(str(memories[0]), anchor=places[0] if len(places) == 1 else None, family=family, session=session,
                    agent=_agent(path), quote=quote, at=details.get("said_at") or log["last_at"],
                    exact=len(places) < 2)
    return True


def _kept_in_range(archive: Archive, family: str, start: int, end: int) -> bool:
    bodies = {row[0] for row in archive.db.execute(
        "SELECT DISTINCT CASE WHEN e.body IN (?,?,?) THEN 'withheld' ELSE 'kept' END FROM members m "
        "JOIN entries e ON e.id=m.entry JOIN conversations c ON c.id=m.chat WHERE c.family=? AND m.position>=? "
        "AND m.position<?", (*WITHHELD, family, start << 20, (end + 1) << 20))}
    return bodies == {"kept"}


# --- Small helpers ----------------------------------------------------------------------------------------------

def _agent(path: Path) -> str:
    return "codex" if transcripts.is_codex_log(path) else "claude-code"


def _openable(path: Path) -> Path:
    """Windows opens a path of 260 characters or more only by its extended spelling."""

    text = str(path)
    if os.name == "nt" and len(text) >= 260 and not text.startswith("\\\\"):
        return Path("\\\\?\\" + text)
    return path


def _too_old(floor: str | None, modified: float) -> bool:
    found = _moment(floor)
    return found is not None and modified <= found.timestamp()


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _moment(value: str | None) -> datetime | None:
    from .conversation_store import moment

    return moment(value)
