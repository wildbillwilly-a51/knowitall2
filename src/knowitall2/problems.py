"""Recorded problems, read for a person: grouped, explained, and judged by whether they need anyone.

``journal.problem`` keeps a raw troubleshooting log: every hiccup, most of which
KnowItAll2 handles by itself (a usage limit it waits out, a busy database, a
review it retries). Shown one line at a time, that log reads as a wall of
alarms. Here each entry is matched to a known kind with plain words: what
happened, what KnowItAll2 does about it, and whether it is normal, unexpected,
or needs a person. Repeats fold into one group with a count and the last time
it happened. Whatever is actually wrong now is judged by the health checks on
Home, not by counting these.

The person can clear the list: the moment of clearing is kept beside the log,
and entries from before it are hidden unless asked for.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from . import journal

CLEARED_FILE = "problems-cleared.json"
EXAMPLES_KEPT = 5
# How far back the grouped list reaches; the log itself is capped by size.
READ_LIMIT = 5000
RECENT_HOURS = 24

# What a kind means for the person: normal (handled on its own), unexpected (it
# carried on, but a developer may want to look if it keeps happening), needs_you.
SEVERITIES = ("normal", "unexpected", "needs_you")


@dataclass(frozen=True)
class Kind:
    key: str
    title: str
    meaning: str
    severity: str
    sources: tuple[str, ...] = ()
    pattern: str = ""
    # Sources named by shape rather than by name, such as every agent hook ("session-start hook (codex)").
    source_pattern: str = ""

    def matches(self, source: str, message: str) -> bool:
        named = any(source == name or source.startswith(name + " ") for name in self.sources)
        shaped = bool(self.source_pattern) and re.search(self.source_pattern, source, re.IGNORECASE) is not None
        if (self.sources or self.source_pattern) and not (named or shaped):
            return False
        return not self.pattern or re.search(self.pattern, message, re.IGNORECASE) is not None


_LEARNING = ("learning", "maintenance", "catalog", "availability")

# Checked in order; the first that matches names the entry. Specific kinds first, then one per part.
KINDS: tuple[Kind, ...] = (
    Kind("usage-limit", "Learning waited for the AI service's usage limit",
         "The AI service KnowItAll2 learns with said its usage limit was reached. Learning paused and carries on by "
         "itself once the limit resets. Nothing is lost; the chats wait their turn.",
         "normal", _LEARNING, r"hit your .*limit|usage limit|rate limit|paused until .*(claude|codex|limit)"),
    Kind("paused", "Learning was paused for a while",
         "Learning was told to wait (for example a pause set by hand). It carries on by itself when the pause ends.",
         "normal", _LEARNING, r"paused until|could not save the backend pause"),
    Kind("no-engine", "Learning could not find its AI tool",
         "Learning needs the Claude Code or Codex command on this computer. Until it is found, nothing new is "
         "learned. If this is still true, Home shows it under Needs you with what to do.",
         "needs_you", ("learning",), r"engine was found|was not found"),
    Kind("database-busy", "The memory store was busy for a moment",
         "Two things used the memory store at the same moment, so one small record (such as a look-up count) was "
         "skipped. Memories were not affected and the agent kept working.",
         "normal", (), r"database is locked|database is busy"),
    Kind("review-answer", "A tidy-up review got an answer it could not use",
         "When KnowItAll2 tidies its memories it asks the AI to review them. An answer did not match what was asked, "
         "so that review was skipped and nothing was changed. It is tried again at the next tidy-up. If this keeps "
         "happening every day, ask an agent working on KnowItAll2 to look at it.",
         "unexpected", ("maintenance",), r"review call failed|invalid review target"),
    Kind("falling-behind", "Tidying up has more waiting than its daily allowance",
         "Tidying up memories may only use a set number of AI calls a day. More was waiting than that covers, so "
         "the rest waits for the following days. A higher daily call limit in Learning settings lets it catch up "
         "faster.",
         "normal", ("maintenance",), r"falling behind"),
    Kind("unconfirmed", "Some tidy-up changes were still waiting to be shared",
         "Tidying up changed some memories before the server confirmed them. The next sync sends them; nothing is "
         "lost.",
         "normal", ("maintenance",), r"not confirmed on the server|before the server confirmed"),
    Kind("chat-unfinished", "Learning from one chat did not finish",
         "Learning from a chat stopped part way. The unfinished part stays waiting and is tried again later.",
         "normal", ("learning",), r"final pass failed|learning call failed|remains pending"),
    Kind("history-stuck", "Learning is held up by a chat history it cannot sort out",
         "One chat's history was recorded in a way learning cannot safely continue from, so learning stopped "
         "before it. This does not fix itself: ask an agent working on KnowItAll2 to look at it.",
         "unexpected", ("learning",), r"transcript aliases|audited history"),
    Kind("update-nothing", "An update check found nothing to update to",
         "KnowItAll2 looked for a newer version and found none it could use. Nothing changed.",
         "normal", ("update",), r"no version to update to"),
    Kind("server-refused-key", "The server no longer accepts this computer",
         "The KnowItAll2 server refused this computer's key, so memories are not shared. If this is still true, "
         "Home shows it under Needs you with what to do.",
         "needs_you", ("sync",), r"no longer accepts"),
    # One per part, for everything not named above.
    Kind("learning", "Learning or tidying up hit an error",
         "One piece of learning or tidying up stopped with an error. KnowItAll2 carried on and tries that piece "
         "again later.",
         "unexpected", _LEARNING),
    Kind("sharing", "Sharing with the server hit an error",
         "Sending or receiving memories, or this computer's report, did not work once. It is tried again at the "
         "next sync.",
         "unexpected", ("sync", "report")),
    Kind("agent-help", "An agent went without KnowItAll2's notes once",
         "KnowItAll2 could not add its notes (a briefing or related memories) to one agent turn. The agent kept "
         "working normally, and the next turn tries again.",
         "unexpected", ("session start", "health notice", "MCP server", "journal"), source_pattern=r"\bhook\b"),
    Kind("knowledge-files", "The knowledge files were not refreshed once",
         "The knowitall2-known folders in your projects could not be rewritten this time. They are rewritten again "
         "at the next change to memories.",
         "unexpected", ("knowledge files",)),
    Kind("app", "The app hit an error",
         "The KnowItAll2 page or its link to the server had an error on one request. It carried on.",
         "unexpected", ("app",)),
    Kind("setup", "An update or setup step did not work",
         "A step of updating or setting up KnowItAll2 failed. Running the update again usually finishes it.",
         "unexpected", ("update", "setup")),
)
_OTHER = Kind("other", "Something unexpected happened",
              "A part of KnowItAll2 recorded an error and carried on.", "unexpected")


def kind_of(entry: dict[str, Any]) -> Kind:
    source, message = str(entry.get("source") or ""), str(entry.get("message") or "")
    return next((kind for kind in KINDS if kind.matches(source, message)), _OTHER)


def cleared_path() -> Path:
    return journal.problems_path().with_name(CLEARED_FILE)


def cleared_at() -> str | None:
    try:
        value = json.loads(cleared_path().read_text(encoding="utf-8")).get("cleared_at")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def clear(*, now: str | None = None) -> str:
    """Hide every problem recorded so far; new ones still show. The log itself is kept for troubleshooting."""

    moment = now or journal.utc_now()
    path = cleared_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"cleared_at": moment}), encoding="utf-8")
    return moment


def groups(entries: Iterable[dict[str, Any]], *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Entries (newest first) folded by kind: needs-you first, then unexpected, then normal; newest first within."""

    moment = now or datetime.now(timezone.utc)
    recent = (moment - timedelta(hours=RECENT_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    folded: dict[str, dict[str, Any]] = {}
    for entry in entries:
        kind = kind_of(entry)
        group = folded.get(kind.key)
        if group is None:
            group = folded[kind.key] = {
                "kind": kind.key, "title": kind.title, "meaning": kind.meaning, "severity": kind.severity,
                "count": 0, "last_at": entry["at"], "first_at": entry["at"], "recent": False, "sources": [],
                "examples": [],
            }
        group["count"] += 1
        group["last_at"] = max(group["last_at"], entry["at"])
        group["first_at"] = min(group["first_at"], entry["at"])
        group["recent"] = group["recent"] or entry["at"] >= recent
        source = str(entry.get("source") or "")
        if source and source not in group["sources"]:
            group["sources"].append(source)
        if len(group["examples"]) < EXAMPLES_KEPT:
            group["examples"].append({name: entry.get(name) for name in ("at", "source", "message")})
    # What may need a person and happened in the last day comes first; an old one is history, newest first.
    order = {severity: index for index, severity in enumerate(SEVERITIES)}
    return sorted(folded.values(), key=lambda group: (
        group["recent"] and order[group["severity"]], group["recent"], group["last_at"]), reverse=True)


def read(*, since: str | None = None, include_cleared: bool = False,
         now: datetime | None = None) -> dict[str, Any]:
    """The grouped problems shown to a person, with when the list was last cleared."""

    cleared = cleared_at()
    entries = journal.read_problems(since=since, limit=READ_LIMIT)
    hidden = 0
    if cleared and not include_cleared:
        # Strictly after: what was on the list in the second it was cleared was seen and cleared.
        shown = [item for item in entries if item["at"] > cleared]
        hidden, entries = len(entries) - len(shown), shown
    return {"groups": groups(entries, now=now), "total": len(entries), "cleared_at": cleared, "hidden": hidden}
