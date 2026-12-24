"""Did it help? Dated results of reading a sample of real chats, kept as data the app shows.

What KnowItAll2 counts by itself (briefings, searches) is activity: it cannot tell whether an agent got what it
needed. That takes someone, or a model, reading chats from start to end. Each time that is done, its totals go in
one JSON file in the data home's ``samples`` folder (``knowitall2 did-it-help add FILE``), and the app's "Did it
help?" page shows every file there, so a later sample needs no change to the program.

A file holds totals only, never what was said in a chat:

    {"format": 1, "id": "2027-01", "from": "2027-01-04", "to": "2027-01-10",
     "method": "what read the chats and by which rules", "chats_available": 64, "notes": ["..."],
     "agents": {"claude-code": {"chats": 10, "needs": 300, "offered": 100, "acted_on": 90, "in_time": 80,
                                "held_missed": 110, "questions": 0, "wrong": 20, "wrong_acted": 2}}}

``needs`` are the moments an agent needed something worth remembering. Of those, ``offered``: KnowItAll2 showed the
right information; ``acted_on``: the agent also used it; ``in_time``: it used it and had not searched another way
first; ``held_missed``: KnowItAll2 held it, at least in part, and the agent did not get it. ``questions``: needs
where the agent asked the user what it should not have had to. ``wrong``: wrong or out-of-date advice shown, and
``wrong_acted``: how much of it the agent acted on. Two samples compare only when their ``method`` is the same.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Sequence

from .files import write_text_atomic
from .paths import data_home

FORMAT = 1
COUNTS = ("chats", "needs", "offered", "acted_on", "in_time", "held_missed", "questions", "wrong", "wrong_acted")
# Each count that is part of another.
_PARTS = (("offered", "needs"), ("acted_on", "offered"), ("in_time", "acted_on"), ("held_missed", "needs"),
          ("questions", "needs"), ("wrong_acted", "wrong"))
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_LONGEST_TEXT = 600
_LARGEST_FILE = 64 * 1024


class SampleError(ValueError):
    """A results file that cannot be shown, with what is wrong with it."""


def folder() -> Path:
    return data_home() / "samples"


def read(path: Path) -> dict[str, Any]:
    """One results file, checked; :class:`SampleError` when its numbers cannot be right."""

    try:
        if path.stat().st_size > _LARGEST_FILE:
            raise SampleError("it is too large to be a results file")
        found = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise SampleError(f"it cannot be read: {exc.strerror or exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise SampleError("it is not valid JSON") from exc
    return check(found)


def check(found: Any) -> dict[str, Any]:
    """The sample with only what the page uses."""

    if not isinstance(found, dict) or found.get("format") != FORMAT:
        raise SampleError(f"it is not a format {FORMAT} results file")
    name = found.get("id")
    if not isinstance(name, str) or not _ID.fullmatch(name):
        raise SampleError("its id must be letters, digits, dots, dashes or underscores")
    first, last = _day(found, "from"), _day(found, "to")
    if last < first:
        raise SampleError("it ends before it starts")
    agents = found.get("agents")
    if not isinstance(agents, dict) or not agents:
        raise SampleError("it has no agents")
    counted = {}
    for agent, counts in agents.items():
        if not _ID.fullmatch(agent):
            raise SampleError("an agent's name must be like claude-code or codex")
        counted[agent] = _counts(agent, counts)
    available = found.get("chats_available")
    if available is not None and (not _whole(available) or available < sum(c["chats"] for c in counted.values())):
        raise SampleError("chats_available must be a whole number, at least the chats read")
    notes = found.get("notes") or []
    if not isinstance(notes, list):
        raise SampleError("notes must be a list")
    return {"id": name, "from": first.isoformat(), "to": last.isoformat(), "method": _text(found.get("method"), "method"),
            "chats_available": available, "notes": [_text(note, "a note") for note in notes], "agents": counted}


def load() -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Every sample kept on this computer, newest first, and the files that could not be read, with why."""

    samples, unreadable = [], []
    for path in sorted(folder().glob("*.json")):
        try:
            sample = read(path)
            if sample["id"] != path.stem:
                raise SampleError(f"its id is {sample['id']}, not its file name")
            samples.append(sample)
        except SampleError as exc:
            unreadable.append({"file": path.name, "problem": str(exc)})
    samples.sort(key=lambda sample: (sample["to"], sample["from"], sample["id"]), reverse=True)
    return samples, unreadable


def add(path: Path, *, replace: bool = False) -> dict[str, Any]:
    """Keep a results file on this computer. One already kept under its id with other numbers is only replaced
    when ``replace`` says so."""

    sample = read(path)
    kept = folder() / f"{sample['id']}.json"
    if kept.exists() and not replace:
        try:
            same = read(kept) == sample
        except SampleError:
            same = False
        if not same:
            raise SampleError(f"{sample['id']} is already kept with other results; add --replace to replace it")
    kept.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(kept, json.dumps({"format": FORMAT, **sample}, indent=1, ensure_ascii=False) + "\n")
    return sample


def speed(times: Sequence[int]) -> dict[str, int] | None:
    """How long answers took, from their times in milliseconds, shortest first (``Store.answer_times``)."""

    if not times:
        return None
    return {"timed": len(times), "half": times[len(times) // 2], "nine_in_ten": times[len(times) * 9 // 10],
            "slowest": times[-1]}


def lines(samples: Sequence[dict[str, Any]], unreadable: Sequence[dict[str, str]]) -> list[str]:
    """The samples for the command line."""

    if not samples and not unreadable:
        return ["No sample of chats has been read yet, so there is nothing to say about whether KnowItAll2 helps."]
    out = []
    if samples:
        out.append("From reading samples of chats. This is what was seen in them: not proof that KnowItAll2 caused it, "
                   "and no ranking of the agents, which did different work.")
    for sample in samples:
        out.append(f"{sample['id']}: {sample['from']} to {sample['to']}")
        for agent, c in sample["agents"].items():
            out.append(
                f"  {agent}: {c['chats']} chats, {c['needs']} needs; right information offered {_share(c, 'offered')}, "
                f"acted on {_share(c, 'acted_on')}, in time {_share(c, 'in_time')}; avoidable questions "
                f"{c['questions']}; wrong or old advice {c['wrong']}, acted on {c['wrong_acted']}")
    out.extend(f"Could not read {item['file']}: {item['problem']}" for item in unreadable)
    return out


def _share(counts: dict[str, int], name: str) -> str:
    return f"{100 * counts[name] / counts['needs']:.0f}%" if counts["needs"] else "-"


def _counts(agent: str, counts: Any) -> dict[str, int]:
    if not isinstance(counts, dict):
        raise SampleError(f"{agent} has no counts")
    for name in COUNTS:
        if not _whole(counts.get(name)):
            raise SampleError(f"{agent}'s {name} must be a whole number")
    if not counts["chats"]:
        raise SampleError(f"{agent} has no chats; leave it out")
    for part, whole in _PARTS:
        if counts[part] > counts[whole]:
            raise SampleError(f"{agent}'s {part} is more than its {whole}")
    if counts["offered"] + counts["held_missed"] > counts["needs"]:
        raise SampleError(f"{agent}'s offered and held_missed are more than its needs")
    return {name: counts[name] for name in COUNTS}


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 9


def _day(found: dict[str, Any], name: str) -> date:
    value = found.get(name)
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise SampleError(f"its {name} must be a day such as 2027-01-04")


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > _LONGEST_TEXT:
        raise SampleError(f"{name} must be a short text")
    return " ".join(value.split())
