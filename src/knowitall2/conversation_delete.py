"""Deleting a conversation: the user's two choices, and a chat they asked not to record.

"Conversation only" removes its text, steps, quotes and search entries, and keeps what was learned from it, marked
as having lost its source. "With what was learned from it" also deletes the memories only that chat supports, their
earlier wordings included. A memory another chat supports on its own stays; so does one the user confirmed apart
from the chat. Either way the chat cannot come back: not from its log, a resumed session, or a branch's copy.

Shared memories are deleted on this computer at once and on the server and the other computers when they next sync;
``pending`` says what has not been sent yet. Backups, and copies made by hand, are out of reach.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator

from . import journal
from .conversation_store import Archive, exists, moment
from .conversations import Source
from .learning import codex_store, moments
from .store import ERASED_TEXT, Store

NOT_RECORDED = "the user asked that this chat not be recorded"


@dataclass
class Plan:
    """What deleting a chat with its knowledge would do, memory by memory: (id, text) or (id, text, why)."""

    family: str
    agent: str
    session: str
    passages: int = 0
    branches: int = 0
    erase: list[tuple[str, str]] = field(default_factory=list)
    keep: list[tuple[str, str, str]] = field(default_factory=list)
    restore: list[tuple[str, str]] = field(default_factory=list)
    natives: list[str] = field(default_factory=list)   # every message its logs hold now, for the deletion itself

    def to_dict(self) -> dict[str, Any]:
        return {"family": self.family, "agent": self.agent, "session": self.session, "passages": self.passages,
                "branches": self.branches,
                "erase": [{"id": item[0], "text": item[1]} for item in self.erase],
                "keep": [{"id": item[0], "text": item[1], "reason": item[2]} for item in self.keep],
                "restore": [{"id": item[0], "text": item[1]} for item in self.restore]}


def plan(archive: Archive, store: Store, family: str, agent: str, session: str) -> Plan:
    """Decide each memory linked to a chat; nothing is changed. In doubt it is kept, and said why."""

    found = Plan(family, agent, session, passages=len(archive._passages_of(archive.db, family)),
                 branches=archive.shared_with(family))
    note_vouched(archive, store)
    found.natives = _natives(archive, family)
    linked = archive.linked_memories(family)
    from_here = {row[0] for row in store.connection.execute(
        "SELECT id FROM records WHERE source_session = ?", (session,)).fetchall()}
    for memory, how in archive.vouched_in(session):   # also what is not linked to a passage, or not yet
        item = linked.setdefault(memory, {"relations": set(), "elsewhere": False})
        item["relations"].add("saved" if how == "made" else "supports")
    saved_here = {memory for memory, item in linked.items() if "saved" in item["relations"]}
    made_from = _made_from(store, from_here | set(linked))
    wanted = from_here | set(linked) | set(made_from)
    known = _Known(store, wanted, session, archive=archive, family=family)
    gone: set[str] = set()

    def decide(memory: str, *, combined: bool) -> None:
        record = store.get(memory)
        if record is None or record.text == ERASED_TEXT:
            return
        why = known.why_kept(record)
        if linked.get(memory, {}).get("elsewhere"):
            why = "another conversation supports it too"
        elif why is None and combined and not made_from[memory] <= gone:
            why = "it was combined with knowledge that did not come only from this conversation"
        elif (why is None and not combined and memory not in from_here and memory not in saved_here
              and not known.first_chat_is_void(record)):
            why = "it was known before this conversation, or from elsewhere"
        if why:
            found.keep.append((memory, record.text, why))
        else:
            found.erase.append((memory, record.text))
            gone.add(memory)

    for memory in sorted(from_here | set(linked)):
        decide(memory, combined=False)
    for memory in made_from:   # in the order they were made, so one made of another follows it
        decide(memory, combined=True)
    found.restore = _current_again(store, gone)
    return found


def _made_from(store: Store, memories: set[str]) -> dict[str, set[str]]:
    """What maintenance made of these memories and has no chat of its own: each with all it was made from."""

    found: dict[str, set[str]] = {}
    waiting = sorted(memories)
    while waiting:
        record = store.get(waiting.pop(0))
        after = store.get(record.superseded_by) if record is not None and record.superseded_by else None
        if after is None or after.source_agent != "maintenance" or after.id in memories or after.id in found:
            continue
        found[after.id] = {row[0] for row in store.connection.execute(
            "SELECT id FROM records WHERE superseded_by = ?", (after.id,)).fetchall()}
        waiting.append(after.id)
    return found


class _Known:
    """What else vouches for memories: other chats that taught them, and the user.

    A chat deleted with what it taught no longer counts, and one that asked not to be recorded (``asking``: this one)
    only for what was saved in it on purpose. Every date a memory was confirmed at must be one that some chat, also such
    a one, explains, and every save on purpose must have been answered in one; otherwise something else vouches for the
    memory, and it is kept.
    """

    def __init__(self, store: Store, memories: set[str], session: str, *, archive: Archive | None = None,
                 family: str = "", asking: bool = False) -> None:
        self.store = store
        self.forgotten = (archive.forgotten() if archive is not None else set()) | (set() if asking else {session})
        self.asked = (_left_out(store, archive) | ({session} if asking else set())) - self.forgotten
        self.void = self.forgotten | self.asked
        self.confirmed: set[str] = set()
        self.taught: set[str] = set()
        self.made_in: dict[str, set[str]] = {}       # the chats that show a memory's first save on purpose
        self.said: dict[str, set[datetime]] = {}     # when chats said what was learned
        answers: dict[str, set[datetime]] = {}       # when a save of what was known already was answered in a chat
        saves: dict[str, set[datetime]] = {}         # when such saves were made; the journal does not say in which chat
        copies = archive.branches(family) if archive is not None else set()
        rows = {*(row for row in _vouching(store) if row[0] in memories),
                *(archive.vouched(memories) if archive is not None else ())}
        own = {(memory, at) for memory, taught_in, at, how in rows
               if taught_in == session and how in _ON_PURPOSE and at}
        for memory, taught_in, at, how in rows:
            if when := moment(at):
                kept = {"saved": answers, "again": saves}.get(how, self.said)
                kept.setdefault(memory, set()).add(when)
            if how == "made":
                self.made_in.setdefault(memory, set()).add(taught_in)
            if how == "confirmed":
                self.confirmed.add(memory)
            elif (how in {"named", "again"} or taught_in in self.forgotten
                  or taught_in in self.asked and how not in _ON_PURPOSE):
                continue
            elif how in _ON_PURPOSE and taught_in != session and (memory, at) in own:
                continue   # a branch repeats the answer to a save, with its time
            elif taught_in in copies and any(row["session"] == taught_in for row in archive.supports([memory])):
                continue   # a branch copied this chat's words: its own passages tell (``linked_memories``)
            else:
                self.taught.add(memory)
        self.answers = answers
        self.unplaced = {memory for memory, made in saves.items() if _unanswered(made, answers.get(memory, set()))}

    def first_chat_is_void(self, record: Any) -> bool:
        """Whether the chat a memory first came from no longer counts. An agent's save on purpose does not say which
        chat it was made in; the answer in that chat does."""

        return record.source_session in self.void or bool(self.made_in.get(record.id, set()) & self.void)

    def why_kept(self, record: Any) -> str | None:
        first_in = self.store.said_in_sessions(record.id) - self.forgotten
        if (record.id in self.taught or first_in - self.asked
                or record.source_session in first_in and record.source_agent != "learner"):
            return "another conversation supports it too"
        if record.id in self.confirmed:
            return "you confirmed it yourself, apart from this conversation"
        if record.id in self.unplaced:
            return "it was also saved on purpose, in a conversation not known here"
        # The activity list is this computer's own; a confirmation on another one shows only in the memory's date.
        confirmed, said = moment(record.confirmed_at), self.said.get(record.id, set())
        if (confirmed is None or record.confirmed_at == record.created_at
                or any(abs(confirmed - at) < timedelta(seconds=2) for at in said)
                or any(_answers(at, confirmed) for at in self.answers.get(record.id, ()))
                or not said and record.verification != "user_stated"):
            return None
        return "it was confirmed apart from what this conversation says"


def _answers(answer: datetime, save: datetime) -> bool:
    return timedelta(seconds=-2) <= answer - save <= timedelta(seconds=60)


def _unanswered(saves: set[datetime], answers: set[datetime]) -> set[datetime]:
    """The saves no known chat shows the answer to. An answer belongs to one save, the latest it can."""

    left = set(saves)
    for answer in sorted(answers):
        if fits := [save for save in left if _answers(answer, save)]:
            left.remove(max(fits))
    return left


_ON_PURPOSE = frozenset({"made", "saved"})
_VOUCHED = frozenset({"confirmed", "restored", "keep", "keep_mine", "use_new", "keep_both", "make_rule"})
_TAUGHT = frozenset({"saved", "saved with a question", "updated", "already known", "said again"})


def _vouching(store: Store, *, after: int = 0) -> Iterator[tuple[str, str, str, str]]:
    """What the journal says vouches for memories, as ``Archive.note_vouched`` keeps it."""

    for row in store.connection.execute(
            "SELECT at, kind, outcome, session, coalesce(agent, '') AS agent, record_ids, CASE WHEN json_valid(details) "
            "THEN json_extract(details, '$.said_at') END AS said_at FROM events WHERE seq > ? AND record_ids != '[]' "
            "AND kind IN ('candidate', 'confirm', 'answer', 'restore', 'remember')", (after,)):
        try:
            named = json.loads(row["record_ids"])
        except (ValueError, TypeError):
            continue
        if row["kind"] == "remember":
            if row["outcome"] in {"already known", "updated"} and row["agent"] not in {"learner", "maintenance"}:
                yield from ((memory, "", row["at"], "again") for memory in named[:1])
        elif row["kind"] != "candidate":
            if row["outcome"] in _VOUCHED:
                yield from ((memory, "", "", "confirmed") for memory in named)
        elif row["session"]:
            for place, memory in enumerate(named):   # the others it names were replaced, or are what it may contradict
                yield (memory, row["session"], str(row["said_at"] or ""),
                       "taught" if place == 0 and row["outcome"] in _TAUGHT else "named")


def _left_out(store: Store, archive: Archive | None) -> set[str]:
    """Sessions the user asked not to record, whether or not the history ever held them."""

    return {row[0][len(SAID_SO):] for row in store.connection.execute(
        "SELECT key FROM meta WHERE substr(key, 1, ?) = ?", (len(SAID_SO), SAID_SO))} | (
            archive.asked() if archive is not None else set())


def _taught_by(store: Store, archive: Archive | None, session: str) -> set[str]:
    return {row[0] for row in _vouching(store) if row[1] == session and row[3] == "taught"} | (
        {memory for memory, how in archive.vouched_in(session) if how == "taught"} if archive is not None else set())


def note_vouched(archive: Archive, store: Store) -> None:
    """Keep that beyond the journal's 90 days, as chats are."""

    after, latest = int(archive.noted("vouched") or 0), store.latest_event()
    if after != latest:
        archive.note_vouched(list(_vouching(store, after=after if after < latest else 0)), latest)


def _current_again(store: Store, gone: set[str]) -> list[tuple[str, str]]:
    """What the memories in ``gone`` had replaced: the newest wording from elsewhere is current again."""

    return [(memory, store.get(memory).text) for memory in _replaced(store, gone)]


def _replaced(store: Store, gone: set[str]) -> dict[str, str]:
    """Each such wording, with the memory in ``gone`` that had taken its place."""

    found: dict[str, str] = {}
    for memory in sorted(gone):
        record = store.get(memory)
        if record is None or record.status != "active":
            continue
        earlier, waiting, seen = [], [memory], {memory}
        while waiting:
            for row in store.connection.execute("SELECT id FROM records WHERE superseded_by = ? AND "
                                                "status = 'superseded'", (waiting.pop(),)).fetchall():
                if row[0] not in seen:
                    seen.add(row[0])
                    waiting.append(row[0])
                    if row[0] not in gone:
                        earlier.append(store.get(row[0]))
        if earlier:
            latest = max(earlier, key=lambda item: (item.confirmed_at or item.created_at, item.id))
            found[latest.id] = memory
    return found


def _restore(store: Store, memories: Iterable[str], now: str) -> None:
    for memory in memories:
        record = store.get(memory)
        if record is not None and record.status == "superseded":
            store.restore(memory, verification=record.verification, now=now)


def delete(archive: Archive, store: Store, family: str, agent: str, session: str, *, with_knowledge: bool) -> Plan:
    """Delete a chat as the user chose. The choice is written down first, and from then on nothing keeps or learns
    from the chat; were this interrupted anywhere, the next background pass carries it through (``finish``)."""

    archive.begin_deletion(family, agent, session, with_knowledge=with_knowledge)
    decided = _carry_out(archive, store, family, agent, session, with_knowledge=with_knowledge)
    finish(archive, store)
    return decided


def _carry_out(archive: Archive, store: Store, family: str, agent: str, session: str, *, with_knowledge: bool) -> Plan:
    decided = plan(archive, store, family, agent, session)
    now = journal.utc_now()
    erase = [item[0] for item in decided.erase] if with_knowledge else []
    archive.note_erased(erase, now, family, instead_of=[item[0] for item in decided.keep])
    store.overwrite_when_freed()
    with store.transaction():   # what comes back and what goes, together
        if with_knowledge:
            _restore(store, [item[0] for item in decided.restore], now)
            store.erase(erase, now=now)
        store.forget_quotes(session)
        journal.record(
            store, "settings", "A conversation was deleted from this computer's history" + (
                f", with {_count(len(erase), 'memory', 'memories')} learned only from it" if with_knowledge else
                "; what was learned from it was kept"), outcome="deleted", agent="user")
    store.empty_log()
    if erase:
        try:
            from . import known

            known.refresh(store.connection)
        except Exception as exc:  # the files are rewritten at the next chat's start as well
            journal.problem("knowledge files", f"not rewritten after a deletion: {type(exc).__name__}")
    moments.forget_news(session=session, memories=erase)
    archive.drop(family, natives=decided.natives)
    archive.empty_log()
    return decided


def _natives(archive: Archive, family: str) -> list[str]:
    """The ids of the messages in the chat's own logs now, stored yet or not; what was saved in it is noted."""

    from . import conversation_log

    found: list[str] = []
    for log in archive.held_by(family):
        path = Path(log["path"])
        try:
            if codex_store.exists(path):
                reading = conversation_log.read(path)
                found += reading.natives
                archive.note_saved(reading)
        except (OSError, ValueError):
            continue
    return found


def finish(archive: Archive, store: Store) -> int:
    """Carry deletions through: go on with an interrupted one, erase again what a change made elsewhere brought back,
    and note what the server has. Returns how many memories the server does not have as deleted yet."""

    from .connected import is_connected
    from .sync import unsent_keys

    for row in archive.deletions():
        _carry_out(archive, store, row["family"], row["agent"], row["session"], with_knowledge=bool(row["knowledge"]))
    settle_requests(archive, store)
    note_vouched(archive, store)
    rows = archive.db.execute("SELECT memory, sent FROM erased").fetchall()
    if not rows:
        return 0
    # Every one, also those the server had: a computer that was away can send an edit it made later than the deletion.
    again = {row["memory"] for row in rows if (record := store.get(row["memory"])) and record.text != ERASED_TEXT}
    if again:
        store.overwrite_when_freed()
        store.erase(sorted(again), now=journal.utc_now())
        moments.forget_news(session="", memories=again)
        store.empty_log()
    if not again and all(row["sent"] for row in rows):
        return 0
    waiting = {key for table, key in unsent_keys(store) if table == "records"} if is_connected() else set()
    waiting |= again
    with archive.db as db:
        db.executemany("UPDATE erased SET sent=? WHERE memory=? AND sent!=?", [
            (sent, row["memory"], sent) for row in rows for sent in (int(row["memory"] not in waiting),)
            if sent or row["memory"] in again])
    return len(waiting & {row["memory"] for row in rows})


def pending(archive: Archive) -> int:
    return int(archive.db.execute("SELECT count(*) FROM erased WHERE sent=0").fetchone()[0]) + len(archive.deletions())


# --- A chat the user asked not to record -------------------------------------------------------------------------

def set_aside(store: Store, session: str, *, archive: Archive | None = None) -> int:
    """Take back what was learned on its own from a chat the user asked not to record; what they or an agent saved
    from it on purpose, confirmed, or said elsewhere stays, and what it had replaced is current again. Retired, not
    erased: ``include`` undoes it, were the request read wrongly. Returns how many."""

    if archive is None and exists():
        with Archive() as found:
            return set_aside(store, session, archive=found)
    now, retired = journal.utc_now(), 0
    ids = {row[0] for row in store.connection.execute(
        "SELECT id FROM records WHERE source_session = ? AND status = 'active' AND source_agent = 'learner'",
        (session,)).fetchall()} | _taught_by(store, archive, session)
    known = _Known(store, ids, session, archive=archive, asking=True) if ids else None
    # What it only said as well goes too when the chat it first came from no longer counts either.
    gone = {memory for memory in ids if (record := store.get(memory)) is not None and record.status == "active"
            and known.first_chat_is_void(record) and known.why_kept(record) is None}
    with store.transaction():
        back = _replaced(store, gone)
        for memory in sorted(gone):
            retired += store.retire(memory, reason=NOT_RECORDED, now=now)
        _restore(store, back, now)
        store.forget_quotes(session)
        earlier = store.get_meta(SAID_SO + session)
        if back or earlier is None:   # which wordings came back, for ``include`` to put them behind again
            store.set_meta(SAID_SO + session, json.dumps({**json.loads(earlier or "{}"), **back}))
        if earlier is None:
            journal.record(store, "settings", "A chat is left out of learning and history, as asked in it. If that was not "
                           f"meant, undo it with: knowitall2 conversations include {session}", outcome="left out",
                           agent="user", session=session)
    moments.forget_news(session=session)
    return retired


def settle_requests(archive: Archive, store: Store) -> None:
    """Take back what was learned from chats that asked not to be recorded; what fails is tried at the next pass."""

    for row in archive.unsettled():
        set_aside(store, row["session"], archive=archive)
        archive.settled(row["family"])


SAID_SO, INCLUDED = "conversations.left-out.", "conversations.include."


def include(store: Store, session: str, *, now: str | None = None) -> int:
    """Undo ``set_aside``: the chat is learned from and kept again, whatever it said about recording until now, and
    what had been learned from it is current. A request made after this counts. Returns how many memories came back."""

    now, back = now or journal.utc_now(), 0
    if exists():
        with Archive() as archive:
            taught = _taught_by(store, archive, session)
    else:
        taught = _taught_by(store, None, session)
    with store.transaction():
        store.set_meta(INCLUDED + session, now)
        for row in store.connection.execute("SELECT id, source_session FROM records WHERE status = 'retired' "
                                            "AND retired_reason = ?", (NOT_RECORDED,)).fetchall():
            if row["source_session"] != session and row["id"] not in taught:
                continue
            record = store.get(row["id"])
            back += store.restore(record.id, verification=record.verification, now=now)
        for older, newer in json.loads(store.get_meta(SAID_SO + session) or "{}").items():
            old, new = store.get(older), store.get(newer)
            if old is not None and new is not None and old.status == new.status == "active":
                store.supersede(older, newer, now=now, reason="the chat that replaced it is learned from again")
        journal.record(store, "settings", "A chat that had been left out is learned from again", outcome="included",
                       agent="user", session=session)
    if exists():
        with Archive() as archive:
            archive.include(session)
    store.connection.execute("DELETE FROM meta WHERE key = ?", (SAID_SO + session,))   # last: until then, asking again finishes what was interrupted
    return back


def included_at(store: Store, session: str) -> datetime | None:
    return moment(store.get_meta(INCLUDED + session)) if session else None


def still_asked(store: Store, session: str, times: Iterable[str | None]) -> bool:
    """Whether a request not to record the chat, made at one of these times, stands: ``include`` undid earlier ones."""

    undone = included_at(store, session)
    return any(undone is None or (at := moment(value)) is None or at > undone for value in times)


class Unknown(Exception):
    """The history file cannot be read now, so whether a chat was deleted from it is not known."""


def is_left_out(agent: str, session: str, path: Path) -> bool:
    """Whether the user deleted this chat or asked not to record it, so nothing learns from it either.

    Raises ``Unknown`` when that cannot be told: the caller then waits, rather than learn from a deleted chat."""

    if not exists():
        return False
    try:
        with Archive() as archive:
            return archive.is_blocked(Source(agent, session, path.name).family)
    except Exception as exc:
        raise Unknown(f"{type(exc).__name__}: {exc}") from exc


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"
