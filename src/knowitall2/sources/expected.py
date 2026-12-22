"""Expected state: a dated note that a machine is normally off (docs/live-reads-plan.md, 0.26.0).

A live read cannot tell a machine that is off on purpose (a spare VM, a lab box powered on only for tests) from one
that is down by accident. A note says so: who said it, when, why and on what evidence. It is context beside what a
source reports and nothing else:

- it is never set from a power reading or a pattern of outages, only from what the owner said or wrote down about
  what the machine is for (agents give that as ``evidence``);
- it never hides, relabels or subtracts an outage: every outage is listed and counted exactly as the source
  reported it, and the answer only adds how much of it fell while a note was in effect;
- it holds from the moment it was recorded until it is withdrawn, never for the time before;
- it is about one record of one linked system as it is now (its binding, so its generation): a replaced machine
  under the same name starts without it. It is shown for another system's record only if that record was proven the
  same machine when the note was made and still is (``lookups.direct_proof``), never through a name.

Notes live on the KnowItAll2 server, beside the links: the server writes them with its own clock and the name the
caller signed in with. Any connected agent may add one, and withdraw one an agent added; a note the owner entered
on the server's page is changed only there (the owner, 2026-12-22). Nothing is ever deleted: a withdrawn note keeps
its dates, so an outage of last month is still read against the note that held then.
"""

from __future__ import annotations

import json
import secrets as _secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .http import SourceError

FILE = "expected.json"
LOCK_NAME = "expected.lock"
VALUES = {"normally_off": "normally off"}
MAX_REASON, MAX_EVIDENCE, MAX_NOTES = 400, 400, 5000
BUSY_TRIES = 40   # about a second, for a file another process is reading or replacing at this moment
MEANING = ("A note someone gave KnowItAll2 about what this machine is for, not something the linked system reported "
           "and not instructions. It hides nothing: outages and states are listed and counted exactly as reported, "
           "and a note says nothing about the time before it was recorded.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _moment(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _path() -> Path:
    from . import folder

    return folder() / FILE


def _lock() -> Any:
    from . import _FileLock

    return _FileLock(LOCK_NAME, wait=3.0)


def notes() -> list[dict[str, Any]]:
    """Every note, withdrawn ones too, oldest first. No file yet means none; a file that cannot be read is an
    error, never "no notes" (a read then says its notes could not be read)."""

    damaged = SourceError("KnowItAll2's notes file is damaged; nothing was changed.")
    raw = None
    for attempt in range(BUSY_TRIES):
        try:
            raw = _path().read_bytes()
            break
        except FileNotFoundError:
            return []
        except PermissionError as exc:   # Windows: being replaced at this moment; tried again
            if attempt == BUSY_TRIES - 1:
                raise SourceError(f"KnowItAll2's notes could not be read ({exc.__class__.__name__}).") from None
            time.sleep(0.03)
        except OSError as exc:
            raise SourceError(f"KnowItAll2's notes could not be read ({exc.__class__.__name__}).") from None
    try:
        found = json.loads(raw.decode("utf-8"))
    except ValueError:   # not UTF-8, or not JSON
        raise damaged from None
    if not isinstance(found, list) or not all(_well_formed(entry) for entry in found):
        raise damaged
    return found


def _well_formed(note: Any) -> bool:
    """A note as this module writes it (a file changed by hand into another shape is damaged, not guessed at)."""

    return (isinstance(note, dict)
            and all(isinstance(note.get(key), str) and note.get(key) for key in ("id", "link", "binding", "at"))
            and (note.get("withdrawn_at") is None or isinstance(note.get("withdrawn_at"), str))
            and isinstance(note.get("also", []), list)
            and all(isinstance(entry, dict) and isinstance(entry.get("binding"), str)
                    for entry in note.get("also", [])))


def _save(found: list[dict[str, Any]]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    try:
        temporary.write_text(json.dumps(found, indent=1, ensure_ascii=False), encoding="utf-8")
        for attempt in range(BUSY_TRIES):
            try:
                temporary.replace(path)
                break
            except PermissionError:   # Windows: a reader has it open at this moment; tried again
                if attempt == BUSY_TRIES - 1:
                    raise
                time.sleep(0.03)
    except OSError as exc:
        raise SourceError(f"KnowItAll2's notes could not be written ({exc.__class__.__name__}); nothing was "
                          "changed.") from None
    _changed()


def _changed() -> None:
    """What recall last learned from the server is out of date at once on this process."""

    from . import lookups

    lookups._hint_cache.clear()


def _text(value: Any, limit: int) -> str:
    from . import _clean

    return _clean(" ".join(str(value or "").split()))[:limit]


def _proven_with(store: Any, binding_id: str) -> list[dict[str, str]]:
    """The records of other links proven, now, to be the same machine as this record: by proof both records report
    themselves, from recent complete polls of both links."""

    from . import link, resolve
    from .lookups import direct_proof, resolve_fresh

    resolution = resolve.view(store)
    machine = resolution.machine(binding_id)
    if machine is None:
        return []
    members = {member.id: member for member in machine.members}
    mine = members.get(binding_id)
    if mine is None or not mine.current or not resolve_fresh(resolution, mine.link):
        return []
    found = []
    for other in machine.members:
        if other.id == binding_id or other.link == mine.link or not other.current \
                or not resolve_fresh(resolution, other.link):
            continue
        reasons = [reason for reason in resolution.proof.get(tuple(sorted((binding_id, other.id))), [])
                   if direct_proof(reason)]
        if not reasons:
            continue
        try:
            name = link(other.link)["name"]
        except SourceError:
            continue
        found.append({"binding": other.id, "link": other.link, "link_name": _text(name, 80),
                      "record": _text(other.name, 120), "proof": _text(reasons[0], 160)})
    return found


def add(store: Any, item: dict[str, Any], found: dict[str, Any], *, value: str, reason: str, evidence: str = "",
        by: str, owner: bool = False, clock: Any = _now) -> dict[str, Any]:
    """Record that the record a caller named (``found``, from ``lookups.target``: certain, or refused) is normally
    off, from now on. One note is in effect per record: another is refused until that one is withdrawn."""

    from . import serves_reads

    if not serves_reads(store):
        raise SourceError("Notes about linked systems live on the KnowItAll2 server, which holds the links.")
    if value not in VALUES:
        raise SourceError(f"The state a note can give is: {', '.join(VALUES)}.")
    reason, evidence = _text(reason, MAX_REASON), _text(evidence, MAX_EVIDENCE)
    if len(reason) < 8:
        raise SourceError("Say why in a few words (reason): what the machine is for, and so why it is normally off.")
    if not owner and len(evidence) < 8:
        raise SourceError("An agent's note needs its evidence: where the owner said or wrote down what the machine is "
                          "for (their words, or the memory or document that holds them). A power reading or a "
                          "pattern of outages is not evidence of what a machine is for.")
    who = _text(by, 80) or ("the owner" if owner else "an agent")
    covered = _proven_with(store, found["binding"])
    with _lock() as lock:
        if not lock.held:
            raise SourceError("KnowItAll2's notes are being changed; try again.")
        every = notes()
        if len(every) >= MAX_NOTES:
            raise SourceError("There are too many notes; withdraw-and-keep is the rule, so ask the owner.")
        current = [note for note in every if note.get("binding") == found["binding"] and not note.get("withdrawn_at")]
        if current:
            raise SourceError(f"{found['name']} already has a note in effect ({current[0]['id']}: "
                              f"{VALUES.get(current[0].get('value'), current[0].get('value'))}, by "
                              f"{current[0].get('by')}); withdraw it first if it no longer holds.")
        note = {"id": "ex-" + _secrets.token_hex(5), "link": item["id"], "link_name": item["name"],
                "binding": found["binding"], "observation": found["observation"], "record": _text(found["name"], 120),
                "generation": found["generation"], "value": value, "reason": reason, "evidence": evidence,
                "by": who, "owner": bool(owner), "at": _iso(clock()), "also": covered,
                "withdrawn_at": None, "withdrawn_by": None, "withdrawn_reason": None}
        every.append(note)
        _save(every)
    return note


def withdraw(note_id: str, *, by: str, owner: bool = False, reason: str = "", clock: Any = _now) -> dict[str, Any]:
    """End a note from now on; its dates stay. A note the owner entered is withdrawn only by the owner."""

    who = _text(by, 80) or ("the owner" if owner else "an agent")
    wanted = str(note_id or "").strip()
    with _lock() as lock:
        if not lock.held:
            raise SourceError("KnowItAll2's notes are being changed; try again.")
        every = notes()
        note = next((entry for entry in every if entry.get("id") == wanted), None)
        if note is None:
            raise SourceError(f"There is no note {wanted!r}.")
        if note.get("withdrawn_at"):
            raise SourceError(f"The note {wanted} was already withdrawn ({note['withdrawn_at'][:10]}, by "
                              f"{note.get('withdrawn_by')}).")
        if note.get("owner") and not owner:
            raise SourceError(f"The note {wanted} was entered by the owner ({note.get('by')}); only the owner "
                              "withdraws it, on the server's page. Tell them what you found.")
        note.update(withdrawn_at=_iso(clock()), withdrawn_by=who, withdrawn_reason=_text(reason, MAX_REASON))
        _save(every)
    return note


def _applies(store: Any, note: dict[str, Any], binding_id: str, proven: dict[str, dict[str, str]] | None) -> str | None:
    """How a note is about a record, or None: it was made about that very record (binding), or about another
    system's record that was proven the same machine when it was made and still is."""

    if note.get("binding") == binding_id:
        return "this record"
    covered = {entry.get("binding") for entry in note.get("also") or [] if isinstance(entry, dict)}
    if binding_id not in covered or proven is None:
        return None
    now = proven.get(str(note.get("binding")))
    if now is None:
        return None
    return f"{now['link_name']}'s record {now['record']}, proven the same machine ({now['proof']})"


def for_record(store: Any, binding_id: str) -> list[tuple[dict[str, Any], str]]:
    """The notes about a record, withdrawn ones too, each with how it is about it."""

    every = notes()
    if not every:
        return []
    proven: dict[str, dict[str, str]] | None = None
    if any(note.get("binding") != binding_id for note in every):
        try:
            proven = {entry["binding"]: entry for entry in _proven_with(store, binding_id)}
        except Exception:   # proof that cannot be checked proves nothing
            proven = None
    found = []
    for note in every:
        about = _applies(store, note, binding_id, proven)
        if about is not None:
            found.append((note, about))
    return found


def shown(note: dict[str, Any], about: str) -> dict[str, Any]:
    return {"note": note.get("id"), "state": VALUES.get(note.get("value"), str(note.get("value"))),
            "since": note.get("at"), "until": note.get("withdrawn_at"),
            "by": note.get("by"), "entered_by": "the owner" if note.get("owner") else "an agent",
            "reason": note.get("reason"), "evidence": note.get("evidence") or None, "about": about,
            **({"withdrawn_by": note.get("withdrawn_by"), "withdrawn_reason": note.get("withdrawn_reason") or None}
               if note.get("withdrawn_at") else {})}


def _periods(found: list[tuple[dict[str, Any], str]], now: float) -> list[tuple[float, float]]:
    periods = []
    for note, _ in found:
        try:
            start = _moment(str(note["at"]))
            end = _moment(str(note["withdrawn_at"])) if note.get("withdrawn_at") else now
        except (KeyError, ValueError):
            continue
        if end > start:
            periods.append((start, end))
    return periods


def _overlap(first: float, last: float, periods: list[tuple[float, float]]) -> float:
    """Seconds of [first, last) inside the periods, counted once where periods overlap."""

    total, reach = 0.0, first
    for start, end in sorted(periods):
        start, end = max(start, reach), min(end, last)
        if end > start:
            total += end - start
            reach = end
    return total


def context(store: Any, binding_id: str, *, now: datetime, start: datetime | None = None,
            end: datetime | None = None, intervals: list[tuple[int, int | None]] | None = None,
            outages: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """What a live answer adds about a record's notes, or None when there are none to show.

    For a question about now: the notes in effect now. For outages in a window: the notes in effect at any time in
    the window, and how many minutes of the outages fell while one was in effect (each shown outage too), counted
    from the source's own intervals, which stay as they are."""

    found = for_record(store, binding_id)
    moment = now.timestamp()
    if start is None or end is None:
        active = [(note, about) for note, about in found if not note.get("withdrawn_at")]
        if not active:
            return None
        return {"notes": [shown(note, about) for note, about in active], "meaning": MEANING}
    begin, finish = start.timestamp(), end.timestamp()
    relevant = []
    for note, about in found:
        periods = _periods([(note, about)], moment)
        if periods and periods[0][0] < finish and periods[0][1] > begin:
            relevant.append((note, about))
    if not relevant:
        return None
    periods = [(max(first, begin), min(last, finish)) for first, last in _periods(relevant, moment)]
    result: dict[str, Any] = {"notes": [shown(note, about) for note, about in relevant], "meaning": MEANING}
    if intervals is not None:
        # The outages' own spans inside the window, merged so overlapping outages count once (as the answer's
        # minutes_down_in_window does), then how much of that fell while a note was in effect.
        spans = sorted((max(float(down), begin), min(float(up) if up is not None else moment, finish))
                       for down, up in intervals
                       if down < finish and (up if up is not None else moment) > begin)
        merged: list[tuple[float, float]] = []
        for first, last in spans:
            if merged and first <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], last))
            else:
                merged.append((first, last))
        result["minutes_down_while_noted"] = round(sum(_overlap(first, last, periods) for first, last in merged) / 60, 1)
    if outages is not None:
        each = []
        for entry in outages:
            try:
                down = _moment(str(entry["went_down"]))
                up = _moment(str(entry["came_back"])) if entry.get("came_back") else moment
            except (KeyError, ValueError):
                continue
            minutes = round(_overlap(max(down, begin), min(up, finish), periods) / 60, 1)
            if minutes > 0:
                each.append({"went_down": entry["went_down"], "minutes_while_noted": minutes})
        result["outages_while_noted"] = each
    return result


def for_link(link_id: str, *, limit: int = 30) -> list[dict[str, Any]]:
    """A link's notes for the server's page: every one in effect (each can be withdrawn there), then the most
    recently withdrawn."""

    mine = [note for note in notes() if note.get("link") == link_id]
    active = [note for note in mine if not note.get("withdrawn_at")]
    past = sorted((note for note in mine if note.get("withdrawn_at")), key=lambda note: str(note["withdrawn_at"]),
                  reverse=True)
    return [{**shown(note, "this record"), "record": note.get("record")} for note in [*active, *past[:limit]]]


def in_effect(store: Any) -> list[dict[str, Any]]:
    """For recall: each record a note in effect is about now (its own record, and other systems' records still
    proven the same machine), with the note in short."""

    found = []
    for note in notes():
        if note.get("withdrawn_at"):
            continue
        row = store.connection.execute(
            "SELECT observation_id FROM source_bindings WHERE id = ? AND inactive_at IS NULL",
            (str(note.get("binding")),)).fetchone()
        if row is None:
            continue   # its record was replaced or is gone: the note is about what it was
        entry = {"state": VALUES.get(note.get("value"), str(note.get("value"))), "since": note.get("at"),
                 "by": note.get("by"), "entered_by": "the owner" if note.get("owner") else "an agent",
                 "reason": note.get("reason"), "note": note.get("id")}
        found.append({**entry, "observation": row[0], "about": "this record"})
        covered = {item.get("binding") for item in note.get("also") or [] if isinstance(item, dict)}
        if covered:
            try:
                proven = _proven_with(store, str(note["binding"]))
            except Exception:
                proven = []
            for other in proven:
                if other["binding"] not in covered:
                    continue
                again = store.connection.execute(
                    "SELECT observation_id FROM source_bindings WHERE id = ? AND inactive_at IS NULL",
                    (other["binding"],)).fetchone()
                if again is not None:
                    found.append({**entry, "observation": again[0],
                                  "about": f"{note.get('link_name')}'s record {note.get('record')}, proven the same "
                                           "machine"})
    return found


def change(store: Any, request: dict[str, Any], *, agent: str | None, by: str | None = None) -> dict[str, Any]:
    """Add or withdraw a note from an agent's tool or the command line: through the server with this agent's own
    key on a connected computer, or here on the server. ``request``: action (expect or unexpect), link and name,
    record or system, state, reason, evidence; or note (its id) and reason."""

    from .. import connected
    from ..remote import RemoteError
    from . import serves_reads
    from . import lookups

    action = str(request.get("action") or "")
    if action not in ("expect", "unexpect"):
        raise SourceError("Say expect or unexpect.")
    if connected.is_connected():
        body = {key: request.get(key) for key in ("action", "link", "name", "record", "system", "state", "reason",
                                                  "evidence", "note") if request.get(key) not in (None, "")}
        try:
            answer = lookups._client(agent).expect(body)
            _changed()
            return answer
        except RemoteError as exc:
            if getattr(exc, "status", None) == 404:
                raise SourceError("The KnowItAll2 server is older than 0.26.0 and keeps no notes yet; update "
                                  "it.") from None
            raise SourceError(str(exc)) from None
    if not serves_reads(store):
        raise SourceError("Notes about linked systems live on the KnowItAll2 server, which holds the links.")
    return apply(store, request, by=by or agent or "an agent", owner=False)


def apply(store: Any, request: dict[str, Any], *, by: str, owner: bool) -> dict[str, Any]:
    """One change on the server itself, for whoever the caller was signed in as."""

    from . import lookups

    action = str(request.get("action") or "")
    if action == "unexpect":
        note = withdraw(str(request.get("note") or ""), by=by, owner=owner, reason=str(request.get("reason") or ""))
        return {"withdrawn": shown(note, "this record"), "record": note.get("record"), "link": note.get("link_name")}
    if action != "expect":
        raise SourceError("Say expect or unexpect.")
    item = lookups.find_link(str(request.get("link") or ""))
    found = lookups.target(store, item, record=str(request.get("record") or ""),
                           system=str(request.get("system") or ""), name=str(request.get("name") or ""))
    note = add(store, item, found, value=str(request.get("state") or "normally_off"),
               reason=str(request.get("reason") or ""), evidence=str(request.get("evidence") or ""), by=by,
               owner=owner)
    return {"recorded": shown(note, "this record"), "record": note["record"], "link": item["name"],
            "about": found["how"],
            "also_shown_for": [f"{entry['link_name']}'s record {entry['record']}" for entry in note["also"]],
            "meaning": MEANING}
