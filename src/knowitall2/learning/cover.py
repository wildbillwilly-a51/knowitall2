"""Chats that wait for their own agent's engine, and the user's say on letting the other one learn them meanwhile.

The user's decision (2026-12-25): whichever agent did the work learns it, and no engine takes over by itself. When
one agent is out of usage, the other may ask the user whether to catch up with it until the first is back, both ways.

Everything here lives on the engine's pause (``availability``), so it ends with it: the first call that succeeds on
the paused engine removes the pause, and the user's answer with it. An answer is never a lasting setting.

- ``waiting``: the chats (by session id) the last run left waiting for the engine;
- ``asked``: when the question was handed to a chat, and which; at most ``ASKS`` chats a pause, hours apart;
- ``answer``: ``catch_up`` or ``wait``, the user's own words, passed on by an agent, the app, or the command line;
- ``told``: the user was told once that a chat waits.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from . import availability
from .state import LockBusy, load_settings, waiting_lock
from ..files import write_text_atomic

CLAUDE, CODEX = "claude-cli", "codex-cli"
AGENT_ENGINES = {"claude-code": CLAUDE, "codex": CODEX}
NAMES = {CLAUDE: "Claude Code", CODEX: "Codex"}
COMPANIES = {CLAUDE: "Anthropic", CODEX: "OpenAI"}
ANSWERS = ("catch_up", "wait")
ASKS = 2
ASK_AGAIN = timedelta(hours=4)
# A pause shorter than this is over before asking about it is worth the user's time. One without a told end is
# worth it once this long has passed and this many calls in a row failed: two timeouts hours apart are no outage.
WORTH_ASKING = timedelta(hours=1)
FAILURES_WORTH_ASKING = 3
NOT_SAVED = "The answer could not be saved just now, so nothing changed. Try again in a moment."
# How long tidying up may wait for an engine before the user hears of it: a weekly limit passes by itself.
LONGEST_LIMIT, LONG_OUT = timedelta(days=8), timedelta(days=3)
WAITING_KEPT = 500


def other(engine: str | None) -> str | None:
    return {CLAUDE: CODEX, CODEX: CLAUDE}.get(engine or "")


def pause(engine: str | None, *, now: datetime | None = None) -> dict[str, Any] | None:
    """The engine's pause now, or None; also None when the pauses cannot be read (nothing is asked or taken over
    on a guess)."""

    try:
        item = availability.active(engine or "", now=now)
        return item if item and _time(item.get("at")) and _time(item.get("retry_at")) else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _open(engine: str) -> bool:
    """Whether ``engine`` has not worked since it was paused: also between two tries, when the pause ran out but
    nothing has called it yet. The next failure carries the answer on, and the next success ends it."""

    try:
        item = availability.read().get(engine)
        return isinstance(item, dict) and availability.goes_on(item, datetime.now(timezone.utc))
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return False


def covered(engine: str) -> bool:
    """Whether the user said the other engine may learn this one's chats while it is paused."""

    return (pause(engine) or {}).get("answer") == "catch_up"


def waiting(engine: str) -> int:
    found = (pause(engine) or {}).get("waiting")
    return len(found) if isinstance(found, list) else 0


def note_waiting(engine: str, sessions: Iterable[str], *, whole: bool, active: Iterable[str] = ()) -> None:
    """The chats a run left waiting; ``whole`` when it looked at every chat, so the others no longer wait, except
    those still going on (``active``), which it did not look into."""

    found = sorted({str(session) for session in sessions})

    def change(item: dict[str, Any]) -> bool:
        before = item.get("waiting") if isinstance(item.get("waiting"), list) else []
        kept = set(before) & set(active) if whole else set(before)
        after = sorted({*kept, *found})[:WAITING_KEPT]
        item["waiting"] = after
        return after != before

    _change(engine, change)


def already_told(engine: str) -> bool:
    """Whether the user already heard, in this pause, that a chat waits; from now on they have. They hear it one
    time, not after every commit."""

    if (pause(engine) or {}).get("told"):
        return True

    def change(item: dict[str, Any]) -> bool:
        item["told"] = True
        return True

    _change(engine, change)
    return False


def answer(engine: str | None, said: str, *, by: str) -> str:
    """Keep the user's answer about ``engine``'s waiting chats; returns what to tell the user."""

    if said not in ANSWERS:
        raise ValueError("the answer must be catch_up or wait")
    if engine not in NAMES:
        raise ValueError("only Claude Code and Codex learn chats")
    if load_settings().api_active:
        return "API-assisted learning waits for the original agent to review its chats."
    name, stand_in = NAMES[engine], NAMES[other(engine)]

    def change(item: dict[str, Any]) -> bool:
        item.update(answer=said, answered_by=by, answered_at=datetime.now(timezone.utc).isoformat())
        return True

    if _open(engine) and not _change(engine, change):
        return NOT_SAVED
    if not _open(engine):
        return (f"{name} is not paused, so its chats are not waiting: it learns them itself. If it runs out of usage, "
                f"they wait, and the user is asked whether {stand_in} should learn them meanwhile.")
    from .. import journal

    chosen = f"{stand_in} learns {name}'s waiting chats until {name} is back" if said == "catch_up" \
        else f"{name}'s chats wait until it is back"
    journal.record_standalone("settings", f"The user's choice: {chosen}", outcome="limits", agent=by)
    return chosen[0].upper() + chosen[1:] + "."


def offer(agent: str, chat: str | None, *, now: datetime | None = None) -> str:
    """The question for ``agent`` to put to its user, or "" when there is none now. Handing it out counts, so
    two chats starting together do not both ask."""

    engine = other(AGENT_ENGINES.get(agent))
    now = now or datetime.now(timezone.utc)
    if engine is None or not chat or pause(AGENT_ENGINES[agent], now=now) is not None:
        return ""
    if not _due(pause(engine, now=now), chat, now) or load_settings().api_active or not installed(AGENT_ENGINES[agent]):
        return ""

    def change(item: dict[str, Any]) -> bool:
        if not _due(item, chat, now):
            return False   # another chat was handed it meanwhile
        item["asked"] = [*_asked(item), {"at": now.isoformat(), "chat": chat}]
        return True

    item = pause(engine, now=now)
    return question(engine, item) if item and _change(engine, change) else ""


def paused_engines() -> list[str]:
    return [engine for engine in (CLAUDE, CODEX) if pause(engine) is not None]


def answerable() -> list[str]:
    """The engines an answer can be about: those paused, or else the one that has not worked since its pause."""

    since_pause = [engine for engine in (CLAUDE, CODEX) if _open(engine)]
    return paused_engines() or (since_pause if len(since_pause) == 1 else [])


def waits_for(agent: str | None, settings: Any) -> str | None:
    """The engine a chat of ``agent`` waits for now, or None; read from the pauses alone, for what is said to the
    user and for doctor (a run decides for itself, ``Engines.waits_for``)."""

    if settings.api_active and (source := AGENT_ENGINES.get(agent or "")):
        return source if pause(source) is not None or not installed(source) else None
    engine = AGENT_ENGINES.get(agent or "") if settings.route_by_source else None
    engine = engine or settings.backend
    stand_in = other(engine)
    if pause(engine) is None:
        # An engine that is not installed is covered by the other one, and its chats then wait for that one.
        return stand_in if pause(stand_in) is not None and not installed(engine) else None
    return None if covered(engine) and pause(stand_in) is None else engine


def upkeep_out(settings: Any, *, now: datetime | None = None) -> dict[str, Any] | None:
    """The engine tidying up waits for, or None: its ``name``, ``since`` when, and whether that is ``late``, longer
    than a limit lasts, so the user has to hear of it.

    It is out until a call works, also while its next try is due (no learner may have run for a weekend); a pause
    nobody tries again for days says nothing."""

    now = now or datetime.now(timezone.utc)
    try:
        items = {name: item for name, item in availability.read().items() if isinstance(item, dict)
                 and now - _time(item.get("retry_at")) <= LONG_OUT}
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if not items:
        return None
    from .engines import upkeep_order

    present = {name for name in (CLAUDE, CODEX) if installed(name)}
    primary = settings.backend if settings.backend in present else other(settings.backend)
    candidates = [name for name in upkeep_order(settings, primary) if name in present]
    if not candidates or any(name not in items for name in candidates):
        return None   # a healthy recent agent can do the work, even if the main one is paused
    engine = candidates[0]
    item = items.get(engine)
    since = _time((item or {}).get("since")) or _time((item or {}).get("at"))
    if item is None or since is None:
        return None
    limit = LONGEST_LIMIT if item.get("category") == "quota" else LONG_OUT
    return {"name": NAMES.get(engine, engine), "since": since, "late": now - since > limit}


def upkeep_help(out: dict[str, Any]) -> str:
    return f"Check that {out['name']} is signed in and has usage left."


def installed(engine: str) -> bool:
    from .extractor import find_claude_cli, find_codex_cli

    return (find_codex_cli() if engine == CODEX else find_claude_cli()) is not None


def problem(engine: str) -> str:
    """Why ``engine``'s chats wait, for the news: "Claude Code is out of usage until about Friday 15:00"."""

    item = pause(engine) or {}
    return f"{NAMES.get(engine, engine)} {why(item)}{back(item)}"


def question(engine: str, item: dict[str, Any]) -> str:
    name, stand_in = NAMES[engine], NAMES[other(engine)]
    count = len(item["waiting"])
    chats = f"{count} chat{'' if count == 1 else 's'}"   # not whose: with routing off, both agents' wait for one
    return (
        f"KnowItAll2 has one question for the user. {name} {why(item)}{back(item)}, so {chats} "
        f"{'waits' if count == 1 else 'wait'} to be learned; nothing is lost by waiting. After answering what the user "
        f"asked, ask them in one or two plain sentences whether {stand_in} should learn those chats until {name} is "
        f"back. Say that it would use their {stand_in} allowance and send the text of those chats to "
        f"{COMPANIES[other(engine)]}. When they answer, call KnowItAll2's `learn` tool with waiting_chats 'catch_up' "
        "or 'wait'. Never answer for them; with no answer, the chats wait.")


def why(item: dict[str, Any]) -> str:
    return "is out of usage" if item.get("category") == "quota" else "cannot run now"


def back(item: dict[str, Any]) -> str:
    """When the engine should be back, in this computer's time; "" when its service did not say."""

    at = _time(item.get("retry_at"))
    if at is None or not str(item.get("reset_source") or "").startswith("backend"):
        return ""
    return f" until about {at.astimezone():%A %H:%M}"


def _due(item: dict[str, Any] | None, chat: str, now: datetime) -> bool:
    if not item or item.get("answer") or not item.get("waiting"):
        return False
    since, until = _time(item.get("since")) or _time(item.get("at")), _time(item.get("retry_at"))
    if since is None or until is None:
        return False
    lasting = item.get("category") == "quota" and until - now >= WORTH_ASKING
    failures = item.get("attempts") if type(item.get("attempts")) is int else 0
    if not lasting and (now - since < WORTH_ASKING or failures < FAILURES_WORTH_ASKING):
        return False
    asked = _asked(item)
    if len(asked) >= ASKS or any(entry.get("chat") == chat for entry in asked):
        return False
    last = max((moment for entry in asked if (moment := _time(entry.get("at")))), default=None)
    return last is None or now - last >= ASK_AGAIN


def _asked(item: dict[str, Any]) -> list[dict[str, Any]]:
    found = item.get("asked")
    return [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []


def _change(engine: str, change) -> bool:
    """Change the engine's pause under the lock every writer of it takes; False when there is none to change,
    ``change`` declined, or it could not be saved."""

    path = availability._path()
    try:
        if not path.exists():
            return False
        with waiting_lock(path.with_suffix(".lock")):
            data = availability.read()
            item = data.get(engine)
            if not isinstance(item, dict) or not change(item):
                return False
            write_text_atomic(path, json.dumps(data, indent=2) + "\n")
            return True
    except (OSError, LockBusy, ValueError):
        return False


def _time(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
        return at if at.tzinfo is not None else None
    except (TypeError, ValueError):
        return None
