"""What the app shows and does: the JSON behind each screen, and the user's actions.

Each request opens the live database, reads what it needs, and closes it.
The app's own reading never counts as an agent using a memory. Changes go
through the same operations as the command line and the MCP tools, recorded
as the user's own, by agent "app".
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .. import __version__, catalog, journal, problems as problem_log, review, samples
from ..agents import AGENT_NAMES, adapter_for, server_launch
from ..agents.setup_state import SetupState, setup_note, setup_state
from ..learning import finder, health as learning_health, moments
from ..learning.extractor import find_claude_cli, find_codex_cli
from ..learning.state import LearnerState, RunLock, load_settings
from ..memory import KINDS, Memory, MemoryInputError, fts_query
from ..paths import data_home, database_path
from ..store import Store
from . import assets, library

APP_AGENT = "app"
KEPT_OUTCOMES = ("saved", "updated", "saved with a question")
CHART_DAYS = 14
RECENT_EVENTS = 8
# How far back the Hiccups page reaches by default (the log itself keeps more, capped by size).
PROBLEM_DAYS = 30
# The days whose searches and briefings the "Did it help?" page times, as `knowitall2 stats` does.
SPEED_DAYS = 7
# The most tidy-up calls a day the Learning page sets (0 turns tidy-up off on this computer).
MAINTENANCE_CALLS_MOST = 100
# What each Activity filter shows. "all" leaves out single candidates, which a
# learning run summarizes; the Learning filter has them.
ACTIVITY_GROUPS: dict[str, tuple[str, ...]] = {
    "all": ("briefing", "recall", "context", "remember", "forget", "restore", "confirm", "question", "answer", "settle", "task",
            "settings", "learning", "change", "maintenance", "catalog", "move"),
    "use": ("briefing", "recall", "context"),
    "learning": ("learning", "candidate", "change", "maintenance", "catalog"),
    "changes": ("remember", "forget", "restore", "confirm", "question", "answer", "settle", "task", "settings",
                "change", "move"),
}
MEMORY_PAGE = 50
# The largest whole number the database takes; a page number or event number past it is refused.
SQLITE_INTEGER_MAX = 2 ** 63 - 1
MEMORY_FILTERS = {
    "status": ("active", "inactive"),
    "kind": KINDS,
    "verification": ("user_stated", "observed", "unverified"),
    "origin": ("user", "learner", "agent", "import"),
    "sort": ("recent", "used", "oldest", "changed", "unused"),
}
_ENGINE_NAMES = {"claude-cli": "Claude Code", "codex-cli": "Codex"}
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class NotFound(LookupError):
    """The thing asked for does not exist (any more)."""


class _Cached:
    """A value that is slow to find (engine discovery runs programs), refreshed every few minutes."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._values: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: Any, compute) -> Any:
        with self._lock:
            found = self._values.get(key)
            if found is not None and time.monotonic() - found[0] < self.seconds:
                return found[1]
        value = compute()
        with self._lock:
            self._values[key] = (time.monotonic(), value)
        return value

    def clear(self) -> None:
        with self._lock:
            self._values.clear()


class _Versioned:
    """A value worked out from the database, kept while the database's ``catalog_version`` stays the same.

    The mark is a hint, so the value also expires after ``seconds``. Only one request works it out at a time;
    the others wait for that answer instead of repeating the work."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._value: tuple[Any, float, Any] | None = None
        self._lock = threading.Lock()

    def get(self, store: Store, compute) -> Any:
        version = (str(store.path), store.catalog_version())
        with self._lock:
            found = self._value
            if found is not None and found[0] == version and time.monotonic() - found[1] < self.seconds:
                return found[2]
            value = compute()
            self._value = (version, time.monotonic(), value)
            return value

    def clear(self) -> None:
        with self._lock:
            self._value = None


def _seen_version() -> str | None:
    from ..update import seen_version

    return seen_version()


# The version this computer had set up when the app started. An update while the window is open installs new
# agent settings that this (old) code would judge outdated: the app says to reopen it instead (2026-12-05: an
# open 0.13.2 window called both agents "not fully connected" after the update to 0.13.4).
_SEEN_AT_START = _seen_version()


def _updated_since_start() -> str | None:
    """The version installed since this app started, when it is not the one running here."""

    seen = _seen_version()
    if seen and seen != _SEEN_AT_START and seen != __version__:
        return seen
    return None


_engines = _Cached(300)
_engine_use = _Cached(60)   # the call ledger is read whole; Home asks often
_agents = _Cached(30)
_knowledge_cache = _Versioned(600)
_elsewhere_cache = _Versioned(600)


# The server's dashboard reads its own database through the same routes (``server.dashboard``).
STORE_OPENER: ContextVar[Callable[[], Store] | None] = ContextVar("knowitall2_store_opener", default=None)


@contextmanager
def open_store() -> Iterator[Store]:
    opener = STORE_OPENER.get()
    store = opener() if opener is not None else Store.open(database_path())
    try:
        yield store
    finally:
        store.close()


def ping(query, body, match) -> dict[str, Any]:
    return {"ok": True, "version": __version__}


def overview(query, body, match) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    shift = _shift_minutes(query)
    today = _local_midnight(now, shift)
    week = today - timedelta(days=6)
    settings = load_settings()
    engine = engine_path(settings.backend)
    with open_store() as store:
        latest = store.latest_event()   # first: an entry written meanwhile is in the feed's next answer
        stats = store.stats()
        periods = {
            "today": _period(store, since=today),
            "week": _period(store, since=week),
        }
        last_runs = store.events(kinds=["learning"], limit=1)
        recent = store.events(kinds=ACTIVITY_GROUPS["all"], limit=RECENT_EVENTS)
        questions = len(review.for_user(store))
        looking = len(review.in_progress(store))
        daily = _daily(store, now=now, shift=shift)
        filed = store.count_unnoted()
        systems = len([count for key, count in store.system_memory_counts().items() if key and count])
        stages = _stages(store, today=today, now=now, period=periods["today"])
    state = LearnerState()
    # The problem log is for troubleshooting, not an alarm: Home's health judges what is wrong now.
    problems_week = problem_log.read(since=_iso(now - timedelta(days=7)), now=now)
    updated = _updated_since_start()
    agents = agent_status()
    if updated:
        # Judged by this older code, the new settings would look outdated: not checked until the window reopens.
        agents = [{**agent, "ok": None, "checks": []} for agent in agents]
    learning = {
        "enabled": settings.enabled, "backend": settings.backend,
        "engine": _ENGINE_NAMES.get(settings.backend, settings.backend), "model": settings.model or "",
        "engine_found": engine is not None, "running": RunLock().busy(),
        "last_run": last_runs[0] if last_runs else None, "last_start": _last_start(),
        "calls_today": state.limited_calls_since(now - timedelta(days=1)), "calls_per_day": settings.max_calls_per_day,
        "now": _now_view(), "latest": next((_news_view(item) for item in moments.news()[:1]), None),
        "engines": _engines_view(settings, today=today, now=now),
    }
    sharing = _sharing()
    health = _health(learning, agents, questions, updated=updated)
    _add_sharing_health(health, sharing)
    update_state = _update_status()
    if not updated:   # a window that is older than the code set up now already says to reopen it
        _add_update_health(health, update_state)
    return {
        "version": __version__, "now": _iso(now), "updated_to": updated,
        "health": health,
        "sharing": sharing,
        "update": update_state,
        "learning": learning,
        "periods": periods,
        "memories": {
            "active": stats["active"], "superseded": stats["superseded"], "retired": stats["retired"],
            "by_kind": stats["by_kind"], "by_verification": stats["by_verification"],
            "projects": stats["projects"], "systems": systems, "unfiled": filed,
        },
        "questions": questions,
        "questions_in_progress": looking,
        # This week's problems, grouped (what a computer's report shows on the server); none of it is an alarm.
        "problems": problems_week["groups"][:5],
        "agents": agents,
        "recent": recent,
        "latest": latest,
        "stages": {**stages, "waiting": _waiting_count.peek()},
        "daily": daily,
    }


# What the four stages of Home count. Agents at work: the projects whose agents used KnowItAll2 today.
_WORK_KINDS = ("briefing", "recall", "context", "remember")
WORKING_NOW_MINUTES = 30


def _stages(store: Store, *, today: datetime, now: datetime, period: dict[str, Any]) -> dict[str, Any]:
    """The numbers behind Home's four stages: agents work, it learns, it remembers, agents get help."""

    projects = store.event_projects(since=_iso(today), kinds=_WORK_KINDS)
    recent = _iso(now - timedelta(minutes=WORKING_NOW_MINUTES))
    chats: set[str] = set()
    for event in store.events(kinds=["learning"], since=_iso(today), limit=500):
        for item in event["details"].get("sessions") or []:
            if isinstance(item, dict) and item.get("session"):
                chats.add(str(item["session"]))
    added = sum(count for _, _, count in store.daily_additions(since=_iso(today), shift_minutes=0))
    return {
        "agents": {"projects": [item["name"] for item in projects],
                   "working_now": [item["name"] for item in projects if item["last"] >= recent]},
        "learns": {"chats": len(chats), "kept": period["learned"], "turned_down": period["rejected"]},
        "remembers": {"added": added, "tidied": period["changes"]},
        "helps": {"briefings": period["briefings"], "briefing_hits": period["briefing_hits"],
                  "searches": period["recalls"], "search_hits": period["recall_hits"]},
    }


FEED_LIMIT = 30


def feed(query, body, match) -> dict[str, Any]:
    """What happened since the page last asked (``after``: the newest entry it has), and what learning is doing.

    Cheap, so Home can ask every few seconds; the summaries are refreshed less often."""

    after = _integer(query, "after") or 0
    with open_store() as store:
        # Oldest first from the cursor: a burst larger than one answer comes in the next ones, and the cursor
        # moves only past what was delivered, or past entries the feed does not show.
        latest = store.latest_event()
        events = store.events(kinds=ACTIVITY_GROUPS["all"], after=after, oldest_first=True, limit=FEED_LIMIT)
    cursor = events[-1]["seq"] if len(events) == FEED_LIMIT else max([latest, after, *(e["seq"] for e in events)])
    return {"events": list(reversed(events)), "latest": cursor, "more": len(events) == FEED_LIMIT,
            "running": RunLock().busy(), "now": _now_view(), "at": _iso(datetime.now(timezone.utc))}


TRACE_DAYS = 30


def trace(query, body, match) -> dict[str, Any]:
    """One real example of the loop: a chat, the memory learned from it, and an agent given it later.

    The newest memory learned in the last month that an agent was later given, or, when there is none, the newest
    one learned, with the missing step shown as missing. ``skip`` picks an earlier example (Show another)."""

    skip = max(_integer(query, "skip") or 0, 0)
    since = _iso(datetime.now(timezone.utc) - timedelta(days=TRACE_DAYS))
    with open_store() as store:
        kept = [event for event in store.events(kinds=["candidate"], since=since, limit=2000)
                if event["outcome"] in KEPT_OUTCOMES and event["record_ids"]]
        used = store.used_since(since)
        ordered = [event for event in kept if used.get(event["record_ids"][0], "") >= event["at"]]
        examples = ordered or kept
        if not examples:
            return {"example": None, "count": 0, "used_examples": False}
        event = examples[skip % len(examples)]
        example = trace_example(
            store, event["record_ids"][0], text=event["summary"],
            chat={"agent": event["agent"], "project_name": event["project_name"],
                  "at": event["details"].get("said_at") or event["at"]},
            learned={"at": event["at"], "outcome": event["outcome"], "kind": event["details"].get("kind")})
    return {"count": len(examples), "used_examples": bool(ordered), "example": example}


def trace_example(store: Any, record_id: str, *, chat: dict[str, Any], learned: dict[str, Any],
                  text: str = "") -> dict[str, Any]:
    """One memory's path for Follow one memory: the chat, its learning, where it stands, and its first uses after.

    ``text`` stands in for a memory that is gone. The server's dashboard builds its computers' examples with it too.
    """

    record = store.get(record_id)
    current, seen = record, set()
    # Bounded, as Memory._standing: a pair synced out of order may name each other.
    while (current is not None and current.status == "superseded" and current.superseded_by
           and current.id not in seen and len(seen) < Memory.REPLACEMENT_STEPS):
        seen.add(current.id)
        current = store.get(current.superseded_by)
    note = store.notes_for([record_id]).get(record_id) or {}
    uses = store.uses_of(record_id, since=learned["at"], limit=3) if record else []
    return {
        "chat": chat,
        "learned": learned,
        "memory": {"id": record_id, "headline": note.get("headline"), "system_name": note.get("system_name"),
                   "text": record.text if record else text,
                   "verification": record.verification if record else None,
                   "status": record.status if record else "gone",
                   "current_id": current.id if current is not None and current.id != record_id else None},
        "uses": uses,
    }


def activity(query, body, match) -> dict[str, Any]:
    group = _one(query, "group") or "all"
    if group not in ACTIVITY_GROUPS:
        raise MemoryInputError(f"Unknown activity filter {group!r}.")
    limit = min(max(_integer(query, "limit") or 60, 1), 200)
    with open_store() as store:
        events = store.events(
            kinds=() if _one(query, "run") or _one(query, "memory") else ACTIVITY_GROUPS[group],
            exclude_kinds=journal.DIAGNOSTIC_KINDS, run_id=_one(query, "run"), record_id=_one(query, "memory"), before=_integer(query, "before"),
            limit=limit + 1,
        )
    more = len(events) > limit
    return {"events": events[:limit], "next": events[limit - 1]["seq"] if more else None}


def did_it_help(query, body, match) -> dict[str, Any]:
    """The kept samples of real chats (``samples``) and how quick answers were. No activity counts: how often
    KnowItAll2 was used says nothing about whether it helped."""

    found, unreadable = samples.load()
    since = _iso(datetime.now(timezone.utc) - timedelta(days=SPEED_DAYS))
    with open_store() as store:
        times = store.answer_times(since=since)
    return {"samples": found, "unreadable": unreadable, "speed": {
        "days": SPEED_DAYS, "searches": samples.speed(times.get("recall") or []),
        "briefings": samples.speed(times.get("briefing") or [])}}


def problems(query, body, match) -> dict[str, Any]:
    """Recorded problems, grouped and explained; cleared ones only when asked for (``all=1``)."""

    include_cleared = _one(query, "all") == "1"
    since = _iso(datetime.now(timezone.utc) - timedelta(days=PROBLEM_DAYS))
    grouped = problem_log.read(since=since, include_cleared=include_cleared)
    cleared = None if include_cleared else grouped["cleared_at"]
    raw = [item for item in journal.read_problems(since=since) if cleared is None or item["at"] > cleared]
    return {**grouped, "problems": raw}


def problems_clear(query, body, match) -> dict[str, Any]:
    """Hide the problems recorded so far: the person has seen them. The raw log is kept for troubleshooting."""

    return {"cleared_at": problem_log.clear(), "message": "Cleared. Only problems from now on will show."}


def doctor(query, body, match) -> dict[str, Any]:
    """The full installation check, including a real MCP handshake; the user asks for it."""

    from ..doctor import run_checks

    checks = [asdict(check) for check in run_checks()]
    _agents.clear()
    return {"checks": checks, "ok": all(check["ok"] for check in checks)}


def memories(query, body, match) -> dict[str, Any]:
    """One page of memories, searched and filtered; reading here never counts as use."""

    chosen = {name: _one(query, name) for name in MEMORY_FILTERS}
    for name, value in chosen.items():
        if value is not None and value not in MEMORY_FILTERS[name]:
            raise MemoryInputError(f"Unknown {name} {value!r}.")
    text = " ".join((_one(query, "q") or "").split())[:200]
    project = _one(query, "project")
    sort = chosen["sort"] or "recent"
    offset = max(_integer(query, "offset") or 0, 0)
    filters = {
        "status": chosen["status"] or "active",
        "project_id": project if project not in (None, "global") else None,
        "global_only": project == "global",
        "kind": chosen["kind"], "verification": chosen["verification"], "origin": chosen["origin"],
        "unused": sort == "unused", "system": _one(query, "system"),
    }
    with open_store() as store:
        if text:
            items, total = store.browse(**filters, ids=_matching_ids(store, text, filters["status"]), order="ids",
                                        limit=MEMORY_PAGE, offset=offset)
        else:
            order = "recent" if sort == "unused" else sort
            items, total = store.browse(**filters, order=order, limit=MEMORY_PAGE, offset=offset)
        _add_notes(store, items)
    return {"items": items, "total": total, "offset": offset, "limit": MEMORY_PAGE}


def _add_notes(store: Store, items: list[dict[str, Any]]) -> None:
    """Each memory's plain summary and system, when the catalog has filed it."""

    notes = store.notes_for([item["id"] for item in items])
    for item in items:
        found = notes.get(item["id"]) or {}
        item["headline"] = found.get("headline")
        item["system_id"] = found.get("system_id")
        item["system_name"] = found.get("system_name")
        item["facet"] = found.get("facet")
        item["facet_label"] = catalog.FACETS.get(found.get("facet") or "", None)


def projects(query, body, match) -> dict[str, Any]:
    with open_store() as store:
        return {
            "projects": store.project_list(),
            "global": store.count_active(project_id=None, scope="global"),
        }


def memory_detail(query, body, match) -> dict[str, Any]:
    record_id = match.group("id")
    with open_store() as store:
        details = store.record_details(record_id)
        if details is None:
            raise NotFound(f"There is no memory [{record_id}].")
        replacement = store.get(details["superseded_by"]) if details["superseded_by"] else None
        questions = [item for item in store.open_questions(limit=review.OPEN_LIMIT)
                     if record_id in item["record_ids"] and not review.is_stale(store, item)]
        events = store.events(kinds=_CHANGE_KINDS, record_id=record_id, limit=40)
        _add_notes(store, [details])
    return {
        "memory": details,
        "replaced_by": replacement.to_dict() if replacement else None,
        "questions": questions,
        "events": events,
    }


def memory_action(query, body, match) -> dict[str, Any]:
    """The user's own change to one memory, made exactly as the command line would."""

    record_id, action = match.group("id"), match.group("action")
    with open_store() as store:
        memory = Memory(store, agent=APP_AGENT)
        if store.get(record_id) is None:
            raise NotFound(f"There is no memory [{record_id}].")
        if action == "correct":
            result = memory.correct(record_id, _text(body, "text"))
            return {"message": f"Saved your correction as [{result.record.id}]; it replaces [{record_id}].",
                    "id": result.record.id}
        if action == "forget":
            message = memory.forget(record_id, reason=_text(body, "reason", required=False) or "forgotten in the app",
                                    by_user=True)
        elif action == "restore":
            message = memory.restore(record_id, by_user=True)   # the app is the user's own hand
        else:
            message = memory.confirm(record_id)
    return {"message": message, "id": record_id}


_CHANGE_KINDS = tuple(kind for kind in journal.EVENT_KINDS if kind not in ("briefing", "recall", "context"))


def _matching_ids(store: Store, text: str, status: str) -> list[str]:
    """Memories matching a search, best first; retired ones match by their words."""

    if status != "active":
        needle = text.casefold()
        return [row.id for row in store.list_inactive(limit=5000)
                if needle in row.text.casefold() or any(needle in subject.casefold() for subject in row.subjects)]
    match = fts_query(text)
    ids = [row.id for row, _ in store.search(match, project_id=None, scope="everywhere", limit=500)] if match else []
    if not ids and len(text) >= 2:
        ids = [row.id for row in store.substring_search(text, project_id=None, scope="everywhere", limit=500)]
    return ids


def _text(body: dict[str, Any], name: str, *, required: bool = True) -> str:
    value = body.get(name)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise MemoryInputError(f"'{name}' is required.")
    return value


def learning(query, body, match) -> dict[str, Any]:
    """Learning's settings, state, the last week's results, and its recent runs."""

    from ..learning import helpers

    now = datetime.now(timezone.utc)
    week = _iso(now - timedelta(days=7))
    settings = load_settings()
    with open_store() as store:
        runs = store.events(kinds=["learning"], limit=40)
        summary = store.candidate_summary(since=week)
        week_runs = store.events(kinds=["learning"], since=week, limit=1000)
        from ..learning.provenance import waiting
        review_progress = {**LearnerState().progress(), "source_pending": len(waiting(store))}
    totals = {"runs": len(week_runs), "sessions": 0, "calls": 0, "review_calls": 0,
              "tokens": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost_usd": 0.0}}
    for event in week_runs:
        details = event["details"]
        totals["sessions"] += len(details.get("sessions") or [])
        totals["calls"] += int(details.get("calls") or 0)
        upkeep = details.get("maintenance") or {}
        totals["review_calls"] += int(upkeep.get("calls") or 0)
        for usage in (details.get("usage") or {}, upkeep.get("usage") or {}):
            for name in totals["tokens"]:
                value = usage.get(name)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    totals["tokens"][name] += value
    return {
        "settings": asdict(settings),
        "api_learning": helpers.status(),
        "review_progress": review_progress,
        "engines": {name: {"name": _ENGINE_NAMES[name], "found": engine_path(name) is not None,
                           "path": str(engine_path(name) or "")} for name in _ENGINE_NAMES},
        "routing": _engines_view(settings, today=_local_midnight(now, _shift_minutes(query)), now=now),
        "running": RunLock().busy(),
        "last_start": _last_start(),
        "calls_today": LearnerState().limited_calls_since(now - timedelta(days=1)),
        "now": _now_view(),
        "news": [_news_view(item) for item in moments.news()[:NEWS_SHOWN]],
        "waiting": _waiting(settings),
        "maintenance": _maintenance_view(settings, now),
        "week": {**totals, "candidates": summary["outcomes"], "reasons": summary["reasons"]},
        "runs": runs,
    }


def _engines_view(settings, *, today: datetime, now: datetime) -> list[dict[str, Any]]:
    """Both learning engines as learning uses them: which chats each learns (its own agent's, when learning is
    routed by source), which one also does the tidying and filing, its model, a pause, and what it did today and
    in the last 7 days, from the call ledger."""

    from ..learning import availability, cover, ledger
    from ..learning.engines import CLAUDE, CODEX, upkeep_target

    windows = {"today": today, "week": now - timedelta(days=7)}
    try:
        use = _engine_use.get(today.isoformat(), lambda: ledger.engine_use(windows))
    except Exception:   # the counts are extra: a ledger that cannot be read leaves them out, not the page
        use = {}
    empty = {"calls": 0, "upkeep": 0, "chats": 0, "took_over": 0}
    rows = []
    by_source = settings.route_by_source or settings.api_active
    for name in (CLAUDE, CODEX):
        primary = name == settings.backend
        if by_source:
            learns = "own"            # chats with its own agent
        else:
            learns = "all" if primary else "none"
        if name == CODEX:
            model, effort = (settings.model if primary and not by_source else settings.codex_model), \
                settings.codex_effort
        else:
            model, effort = (settings.model if primary and not by_source else settings.claude_model), None
        try:
            paused = availability.active(name)
        except Exception:
            paused = None
        counts = use.get(name, {})
        rows.append({
            "key": name, "name": _ENGINE_NAMES[name], "found": engine_path(name) is not None, "primary": primary,
            "learns": learns, "model": model or "", "effort": effort or "",
            "paused_until": paused.get("retry_at") if paused else None,
            # Its chats that wait for it, and whether the user let the other engine learn them until it is back.
            "waiting": cover.waiting(name), "covered": cover.covered(name),
            "today": counts.get("today", empty), "week": counts.get("week", empty),
        })
    target = upkeep_target(settings, {row["key"] for row in rows if row["found"]},
                           {row["key"] for row in rows if row["paused_until"]})
    for row in rows:
        row["upkeep"] = row["key"] == target
    return rows


def conversations_status(query, body, match) -> dict[str, Any]:
    """Settings and counts. No chat's words are in a GET: the server's view of this computer reads those."""

    from .. import conversation_control

    return conversation_control.status()


def conversations_settings(query, body, match) -> dict[str, Any]:
    """The user's choices about conversation history; turning it on is their consent."""

    from .. import conversation_control

    chosen = {}
    for name, kind in (("on", bool), ("old_chats", bool), ("keep_days", int), ("max_megabytes", int)):
        if name in body:
            if type(body[name]) is not kind:
                raise MemoryInputError(f"'{name}' must be {'true or false' if kind is bool else 'a whole number'}.")
            chosen[name] = body[name]
    try:
        said = conversation_control.change(**chosen, agent=APP_AGENT)
    except ValueError as exc:
        raise MemoryInputError(str(exc)) from None
    return {**conversation_control.status(), "message": " ".join(said) or "Nothing changed."}


def conversations_read(query, body, match) -> dict[str, Any]:
    """The chats, or a memory's sources, read only by the page on this computer (a POST, which no server can ask)."""

    from .. import conversation_command, conversation_delete, conversation_view
    from ..conversation_store import Archive, exists

    what = match["what"]
    if not exists():
        return {"chats": []} if what == "list" else {"sources": [], "notes": []}
    with Archive() as archive, open_store() as store:
        if what == "list":
            return {"chats": [{key: value for key, value in row.items() if key != "family"}
                              for row in archive.conversations(limit=200)]}
        if what == "sources":
            found = conversation_view.origins(archive, store, str(body.get("id") or ""))
            if found is None:
                raise NotFound("There is no such memory.")
            return found
        chosen = conversation_command.one_chat(archive, str(body.get("session") or ""))
        return conversation_delete.plan(archive, store, *chosen).to_dict()


def conversations_delete(query, body, match) -> dict[str, Any]:
    from .. import conversation_command, conversation_delete
    from ..conversation_store import Archive

    with_knowledge = body.get("with_knowledge")
    if not isinstance(with_knowledge, bool):
        raise MemoryInputError("'with_knowledge' must be true or false.")
    with Archive() as archive, open_store() as store:
        chosen = conversation_command.one_chat(archive, str(body.get("session") or ""))
        decided = conversation_delete.delete(archive, store, *chosen, with_knowledge=with_knowledge)
        pending = conversation_delete.pending(archive)
    return {**decided.to_dict(), "pending": pending}


def learning_helpers(query, body, match):
    from ..learning import helpers
    values = body.get("values", {})
    if not isinstance(values, dict):
        raise MemoryInputError("Invalid AI helper settings.")
    return helpers.action(body.get("action"), values, expected=body.get("expected"))


def learning_settings(query, body, match) -> dict[str, Any]:
    """The user's learning choices; turning it on is the user's consent."""

    from ..learning import api_engine, availability
    from ..learning.command import BACKENDS, configure_learning
    from ..learning.state import save_settings

    settings = load_settings(to_change=True)
    before = asdict(settings)
    # Accept 0.39 dashboard submissions until helper preferences are first saved.
    # A stale page cannot silently undo a newer master switch.
    if any(k.startswith("api_") for k in body):
        from ..learning import helper_settings
        if "api_helpers" in helper_settings._config():
            raise MemoryInputError("Reload Learning and use the AI helpers controls.")
    for name in ("api_quick_model", "api_filing_model"):
        if name in body:
            value = body[name]
            if not isinstance(value, str) or (value and value not in api_engine.RATES):
                raise MemoryInputError("Choose the agent or a listed OpenAI model.")
            setattr(settings, name, value)
    if "api_fallback" in body:
        if not isinstance(body["api_fallback"], bool):
            raise MemoryInputError("Choose whether to use the agent when the API is unavailable.")
        settings.api_fallback = body["api_fallback"]
    for name, low, high in (("max_calls_per_run", 1, 50), ("max_calls_per_day", 1, 500), ("settle_minutes", 15, 480),
                            ("api_limit_usd", 0, api_engine.MAX_ALLOWANCE),
                            ("maintenance_calls_per_day", 0, MAINTENANCE_CALLS_MOST)):
        if name in body:
            value = body[name]
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise MemoryInputError(f"{name.replace('_', ' ')} must be a whole number from {low} to {high}.")
            setattr(settings, name, value)
    if settings.max_calls_per_day != before["max_calls_per_day"]:
        settings.daily_limit_chosen = True   # an update leaves a limit the user set as it is
    backend = body.get("backend")
    if backend is not None and backend not in BACKENDS:
        raise MemoryInputError(f"Unknown engine {backend!r}.")
    model = body.get("model")
    if model is not None and (not isinstance(model, str) or len(model) > 80
                              or not all(character.isalnum() or character in "._:-" for character in model)):
        raise MemoryInputError("The model name may use letters, digits, and . _ : - only.")
    enable = body.get("enabled")
    if enable is not None and not isinstance(enable, bool):
        raise MemoryInputError("'enabled' must be true or false.")
    if (settings.api_quick_model or settings.api_filing_model) and not settings.api_limit_usd:
        raise MemoryInputError("Set a monthly API allowance of at least $1 or choose the agent for both steps.")
    if enable or (enable is None and settings.enabled and (backend or model)):
        configure_learning(settings, enable=True, backend=backend, model=model or None, agent=APP_AGENT)
    elif enable is False and settings.enabled:
        configure_learning(settings, enable=False, agent=APP_AGENT)
    else:
        # Learning stays off: the engine chosen is kept for when it is turned on.
        from ..learning.command import _default_model, _engine_path

        if backend and backend != settings.backend:
            settings.backend = backend
            if not model:
                settings.model, settings.model_chosen = _default_model(backend, _engine_path(backend)), False
        if model:
            settings.model, settings.model_chosen = model, True
        save_settings(settings)
    for stage in ("quick", "filing"):
        if any(before[key] != getattr(settings, key) for key in (f"api_{stage}_model", "api_limit_usd")):
            availability.clear("openai-" + stage)
    changed = [name.replace("_", " ") for name in ("max_calls_per_run", "max_calls_per_day", "settle_minutes",
                                                   "maintenance_calls_per_day")
               if before[name] != getattr(settings, name)]
    if changed:
        journal.record_standalone(
            "settings", "Learning limits changed: " + ", ".join(
                f"{name} {getattr(settings, name.replace(' ', '_'))}" for name in changed),
            outcome="limits", agent=APP_AGENT,
        )
    _engines.clear()
    _waiting_count.stale()
    return {"settings": asdict(settings), "message": "Learning is on." if settings.enabled else "Learning is off."}


def _maintenance_view(settings, now: datetime) -> dict[str, Any] | None:
    """Tidy-up's allowance and its last measured state here; None while learning or tidy-up is off.

    The state is measured only on the computer that runs tidy-up (``status`` is None elsewhere, or when the last
    measurement is days old). Falling behind is shown here, not in the problem log: it is about the allowance."""

    if not settings.enabled or not settings.maintenance_calls_per_day:
        return None
    return {"calls_per_day": settings.maintenance_calls_per_day, "status": learning_health.maintenance_status(now)}


def learning_waiting(query, body, match) -> dict[str, Any]:
    """The user's answer in the app: whether the other engine learns a paused engine's waiting chats."""

    from ..hooks import answer_waiting
    from ..learning import cover

    engine, answer = body.get("engine"), body.get("answer")
    if engine not in cover.NAMES or answer not in cover.ANSWERS:
        raise MemoryInputError("Choose Claude Code or Codex, and catch_up or wait.")
    message = answer_waiting(engine, answer, by=APP_AGENT)
    _waiting_count.stale()
    return {"message": message}


def learning_run(query, body, match) -> dict[str, Any]:
    """Start a background learning run now, instead of waiting for the next session."""

    from ..hooks import maybe_start_learner

    if not load_settings().enabled:
        raise MemoryInputError("Learning is off. Turn it on first.")
    if RunLock().busy():
        return {"started": False, "message": "A learning run is already in progress."}
    if not maybe_start_learner(force=True):
        raise MemoryInputError("The learning run could not be started.")
    _waiting_count.stale()
    return {"started": True, "message": "Learning started. It only reads sessions that have been idle for a while."}


NEWS_SHOWN = 12


def _now_view() -> dict[str, Any] | None:
    """What the learner is doing right now, in plain words, or None."""

    state = moments.read_now()
    if state is None:
        return None
    reason = str(state.get("reason") or "")
    return {"since": state.get("since"), "doing": state.get("doing") or "learning",
            "why": moments.why(reason, str(state.get("detail") or "")) if reason and reason != "catch-up" else "",
            "folder": Path(str(state["folder"])).name if state.get("folder") else ""}


def _news_view(item: dict[str, Any]) -> dict[str, Any]:
    """One news entry for the app: what happened, in plain words, without the session files."""

    folders = [Path(folder).name for folder in item.get("folders") or [] if folder]
    return {
        "id": item.get("id"), "at": item.get("at"), "reason": item.get("reason"), "status": item.get("status"),
        "why": moments.why(str(item.get("reason") or ""), str(item.get("detail") or "")),
        "folders": list(dict.fromkeys(folders)), "saved": item.get("saved") or [], "updated": item.get("updated") or [],
        "already_known": item.get("already_known") or 0, "questions": item.get("questions") or 0,
        "turned_down": item.get("turned_down") or [], "partial": bool(item.get("partial")),
        "problem": item.get("problem") or "", "limit": item.get("limit"), "run": item.get("run") or "",
        "sessions": len(item.get("sessions_learned") or []),
        "can_learn_anyway": bool(item.get("requests")) and (item.get("status") == "limit" or bool(item.get("partial"))),
    }


def learning_anyway(query, body, match) -> dict[str, Any]:
    """Learn a session that waited for the daily limit now, without the limit (the user's choice)."""

    from ..hooks import maybe_start_learner

    if not load_settings().enabled:
        raise MemoryInputError("Learning is off. Turn it on first.")
    item = moments.find_news(match.group("id"))
    if item is None or not item.get("requests"):
        raise NotFound("That learning result is no longer available.")
    for request in item["requests"]:
        moments.request(transcript=request.get("transcript"), session_id=request.get("session_id"),
                        agent=request.get("agent") or "", cwd=request.get("cwd"),
                        reason=request.get("reason") or "asked", detail=request.get("detail") or "",
                        ignore_limit=True)
    started = maybe_start_learner(requests=True)
    return {"started": True, "message": "Learning it now." if started
            else "A learning run is in progress; it learns this before it stops."}


class _Background:
    """A count too slow to work out while the page waits, worked out in a background thread instead.

    The page gets the last count and when it was made, at once. A count older than ``seconds`` (or one marked
    stale) starts one new count in the background; only one runs at a time. The last good count is kept in a
    small file, so a newly opened window shows it with its age instead of nothing."""

    # After a failed count, how long before the next try.
    RETRY_SECONDS = 5 * 60

    def __init__(self, name: str, seconds: float, compute) -> None:
        self.name = name
        self.seconds = seconds
        self.compute = compute
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stale = False
        self._tried: float | None = None   # when the last count started (monotonic), to back off after a failure
        self._memory: tuple[str, dict[str, Any]] | None = None   # (home it belongs to, saved count)

    def _file(self) -> Path:
        return data_home() / f"app-{self.name}.json"

    def _saved(self) -> dict[str, Any] | None:
        home = str(data_home())
        if self._memory is not None and self._memory[0] == home:
            return self._memory[1]
        try:
            found = json.loads(self._file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(found, dict) or not isinstance(found.get("at"), str):
            return None
        self._memory = (home, found)
        return found

    def get(self, *, changed_at: str | None = None) -> dict[str, Any]:
        """The last count, starting a new one when it is old. ``changed_at``: when what it counts last changed
        (a learning run finished); a count made before that is old."""

        with self._lock:
            saved = self._saved()
            running = self._thread is not None and self._thread.is_alive()
            old = (saved is None or self._stale or _age_seconds(saved.get("at")) > self.seconds
                   or bool(changed_at and changed_at > str(saved.get("at"))))
            failed = bool(saved and saved.get("failed_at"))
            waited = not failed or self._tried is None or time.monotonic() - self._tried > self.RETRY_SECONDS
            if old and not running and (waited or self._stale):
                self._stale = False
                self._tried = time.monotonic()
                self._thread = threading.Thread(target=self._run, args=(data_home(),), daemon=True,
                                                name=f"knowitall2-app-{self.name}")
                self._thread.start()
                running = True
        return self._shown(saved, running, old)

    @staticmethod
    def _shown(saved: dict[str, Any] | None, running: bool, old: bool) -> dict[str, Any]:
        result = dict(saved.get("value") or {}) if saved else {}
        result.update({"as_of": saved.get("at") if saved else None, "refreshing": running,
                       "stale": bool(saved) and old and not running, "failed_at": (saved or {}).get("failed_at")})
        return result

    def peek(self) -> dict[str, Any] | None:
        """The last count and when it was made, without starting a new one (Home shows it only when known)."""

        with self._lock:
            saved = self._saved()
            running = self._thread is not None and self._thread.is_alive()
        if not saved:
            return None
        return self._shown(saved, running, _age_seconds(saved.get("at")) > self.seconds)

    def stale(self) -> None:
        """What the count depends on changed (the user started learning, or chose to catch up)."""

        with self._lock:
            self._stale = True

    def wait(self, timeout: float = 10) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _run(self, home: Path) -> None:
        # A count is as old as the moment it started reading: a learning run that ends while it reads makes it old.
        started = _iso(datetime.now(timezone.utc))
        try:
            value = self.compute()
        except Exception as exc:   # the page says it plainly; the last good count stays
            value = {"error": str(exc)}
        moment = _iso(datetime.now(timezone.utc))
        saved = {"at": started, "value": value}
        with self._lock:
            if str(data_home()) != str(home):
                return   # the data home changed meanwhile (tests); this count is not for it
            if "error" in value:
                self._tried = time.monotonic()   # the wait before the next try starts from the failure
            previous = self._saved()
            if "error" in value and previous:
                # The last good count stays, with its own time; the failure is said beside it.
                saved = {"at": previous["at"], "failed_at": moment,
                         "value": {**(previous.get("value") or {}), "error": value["error"]}}
            self._memory = (str(home), saved)
            try:
                home.mkdir(parents=True, exist_ok=True)
                temporary = self._file().with_suffix(".tmp")
                temporary.write_text(json.dumps(saved), encoding="utf-8")
                temporary.replace(self._file())
            except OSError:
                pass   # kept in memory for this window


def _age_seconds(iso: Any) -> float:
    try:
        moment = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    return (datetime.now(timezone.utc) - moment).total_seconds()


WAITING_COUNT_SECONDS = 600


def _count_waiting() -> dict[str, Any]:
    """How many chats look ready for learning, and how many are still going: the learner's own dry run.

    It reads every chat file on the computer, which takes a while with years of chats, so it runs in the
    background (``_waiting_count``), never while the page waits, and in a process of its own at a lower
    priority (``app/waiting.py``): in this process it held the interpreter and slowed every screen. It is an
    estimate: the learner checks each chat again, against its budget and engine, when it runs."""

    import shutil
    import subprocess
    import sys
    import tempfile

    from ..agents.base import console_python
    from ..hooks import _learner_environment

    # The app's own working folder and environment, so a relative KNOWITALL2_HOME, CODEX_HOME or
    # CLAUDE_CONFIG_DIR means the same folders to the count as to the app. The worker lowers its own priority
    # on Linux and macOS; Windows starts it below normal.
    options: dict[str, Any] = {}
    python = sys.executable
    if sys.platform == "win32":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        python = console_python()   # python.exe beside the app's pythonw.exe, so a failure says why
    folder = tempfile.mkdtemp(prefix="knowitall2-waiting-")
    out = Path(folder) / "count.json"
    process = None
    try:
        process = subprocess.Popen(
            [python, "-B", "-P", "-m", "knowitall2.app.waiting", "--out", str(out)],
            env=_learner_environment(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, **options,
        )
        with _workers_lock:
            _workers[process] = folder
        try:
            _, errors = process.communicate(timeout=WAITING_COUNT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise RuntimeError(f"counting took longer than {WAITING_COUNT_SECONDS // 60} minutes") from None
        try:
            found = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            detail = (errors or b"").decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError(detail[-1] if detail else f"the count stopped (exit {process.returncode})") from None
    finally:
        with _workers_lock:
            _workers.pop(process, None)
        shutil.rmtree(folder, ignore_errors=True)
    if not isinstance(found, dict):
        raise RuntimeError("the count gave no answer")
    if "error" in found:
        raise RuntimeError(str(found["error"]))
    return found


# Counts running in their own process, with their folders, so the app stops them when it stops.
_workers: dict[Any, str] = {}
_workers_lock = threading.Lock()


def stop_workers() -> None:
    """Stop any count still running, and remove its folder: the app is closing."""

    import shutil

    with _workers_lock:
        running = list(_workers.items())
        _workers.clear()
    for process, folder in running:
        try:
            process.kill()
            process.wait(timeout=5)
        except Exception:
            pass
        shutil.rmtree(folder, ignore_errors=True)


_waiting_count = _Background("waiting", 15 * 60, _count_waiting)


def _waiting(settings) -> dict[str, Any]:
    """The last count of chats ready to learn from, with when it was made; a new count runs in the background."""

    last = _last_learning_end()
    return _waiting_count.get(changed_at=last)


def _last_learning_end() -> str | None:
    """When the last learning run ended (its journal entry), so a count made before it is not shown as new."""

    try:
        with open_store() as store:
            runs = store.events(kinds=["learning"], limit=1)
    except Exception:
        return None
    return runs[0]["at"] if runs else None


def questions(query, body, match) -> dict[str, Any]:
    """Questions waiting for the user (plain words, details on request), those being looked into, and the latest."""

    with open_store() as store:
        for_you = review.for_user(store)
        looking = review.in_progress(store)
        for item in [*for_you, *looking]:
            records = [store.get(record_id) for record_id in item["record_ids"]]
            item["memories"] = [record.to_dict() for record in records if record is not None]
            _add_notes(store, item["memories"])
        answered = store.answered_questions(limit=15)
    labels = {option["key"]: option["label"] for options in review.PLAIN_LABELS.values()
              for option in ({"key": key, "label": label} for key, label in options.items())}
    for item in answered:
        choice, _, rest = (item["answer"] or "").partition(" ")
        item["answer_label"] = labels.get(choice, item["answer"])
        item["settled_by"] = rest.strip("() ").removeprefix("settled by ") if rest.startswith("(settled by") else "you"
    return {"for_you": for_you, "in_progress": looking, "answered": answered}


def answer_question(query, body, match) -> dict[str, Any]:
    """The user's own choice, applied with the user's full authority; "not sure" changes nothing."""

    choice = _text(body, "choice").strip()
    with open_store() as store:
        question = store.question(match.group("id"))
        if question is None:
            raise NotFound(f"There is no question [{match.group('id')}].")
        message = review.answer(Memory(store, agent=APP_AGENT), match.group("id"), choice)   # "not_sure" too
        remaining = len(review.for_user(store))
    return {"message": message, "remaining": remaining}


def knowledge(query, body, match) -> dict[str, Any]:
    """Everything KnowItAll2 knows, by area and system."""

    with open_store() as store:
        def build() -> dict[str, Any]:
            records = store.noted_records()
            return library.overview(store, records, _elsewhere(store, records=records))

        found = _knowledge_cache.get(store, build)
        if _one(query, "search") is not None:
            text = " ".join((_one(query, "search") or "").split())[:200]
            scope = _one(query, "shelf") or ""
            match_type = _one(query, "match") or "all"
            if scope not in ("", *library.SHELVES) or match_type not in ("all", "names", "sections", "sources"):
                raise MemoryInputError("Unknown library search option.")
            return library.search(store, found, text, scope, match_type)
        found = dict(found)
        found["requests"] = len(store.tasks(status="open", kind="find_out"))
    return found


_inventory_cache = _Versioned(120)


def inventory_home(query, body, match) -> dict[str, Any]:
    """The Inventory: every asset as a row, or with ``search``, the assets that match and what matched."""

    with open_store() as store:
        if _one(query, "search") is not None:
            return assets.search(store, " ".join((_one(query, "search") or "").split())[:200])
        return _inventory_cache.get(store, lambda: assets.home(store))


def inventory_assert(query, body, match) -> dict[str, Any]:
    """Say two records are one machine, or not (or that one record is not the machine it was put with): an
    assertion every computer's resolver reads after the next sync. Nobody has to; it is there when wanted."""

    from ..sources import assertions

    action = _text(body, "action").strip()
    first = _text(body, "first").strip()
    with open_store() as store:
        now = Memory(store, agent=APP_AGENT).now()
        try:
            if action == "same":
                assertions.say(store, "same_as", first, _text(body, "second").strip(), by="you in the Inventory",
                               reason="", now=now)
                message = "Recorded as one machine."
            elif action == "apart":
                assertions.say(store, "not_same_as", first, _text(body, "second").strip(), by="you in the Inventory",
                               reason="", now=now)
                message = "Recorded as separate machines."
            elif action == "apart_all":
                others = body.get("others") if isinstance(body, dict) else None
                if not isinstance(others, list) or not all(isinstance(item, str) for item in others) or not others:
                    raise MemoryInputError("Say which records it was put with.")
                assertions.apart_from_all(store, first, others[:8], by="you in the Inventory",
                                          reason="", now=now)
                message = "Recorded as a separate machine."
            else:
                raise MemoryInputError("action must be same, apart or apart_all.")
        except assertions.AssertionError_ as exc:
            raise MemoryInputError(str(exc)) from None
    _inventory_cache.clear()
    return {"message": message}


def inventory_record(query, body, match) -> dict[str, Any]:
    """One asset's record; the shared read projection for the computer and server dashboards."""

    with open_store() as store:
        found = assets.record(store, match.group("id"), _elsewhere(store))
    if found is None:
        raise NotFound("That system is not known.")
    return found


def _elsewhere(store: Store, *, records: list[dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """``catalog.named_elsewhere``, read once for the systems the user opens one after another."""

    return _elsewhere_cache.get(store, lambda: catalog.named_elsewhere(store, records=records))


def knowledge_profile(store: Store, system_id: str, *, compact: bool = False) -> dict[str, Any]:
    """The shared read projection for the computer and server dashboards."""

    system = store.system(system_id)
    if system is None:
        raise NotFound("That system is not known.")
    records = store.system_records(system_id)
    elsewhere = _elsewhere(store)
    shown = catalog.profile(store, system, elsewhere=elsewhere, records=records, include_records=not compact)
    shown["guide"] = library.guide(store, system, records, elsewhere)
    if compact and (inventory := library.system_inventory(store, system, records, elsewhere)) is not None:
        shown["inventory"] = inventory
    shown["requests"] = store.tasks(status=None, kind="find_out", system_id=system_id)[-10:]
    shown["facet_labels"] = catalog.FACETS
    names = {item["id"]: item["name"] for item in store.project_list()}
    shown["main_project_name"] = names.get(shown["main_project"])
    return shown


def knowledge_system(query, body, match) -> dict[str, Any]:
    with open_store() as store:
        shown = knowledge_profile(store, match.group("id"), compact=_one(query, "view") == "guide")
        folder = finder.folder_for(store, shown, shown)
    settings = load_settings()
    shown["finding"] = finder.status(shown["id"])
    shown["search"] = {"folder": folder.name if folder else "",
                       "engine": _ENGINE_NAMES.get(settings.backend, settings.backend)}
    return shown


def knowledge_find(query, body, match) -> dict[str, Any]:
    """Start one agent looking up the system's missing parts in its project folder, now (the user's choice)."""

    with open_store() as store:
        if store.system(match.group("id")) is None:
            raise NotFound("That system is not known.")
    return finder.start(match.group("id"))


def knowledge_tell(query, body, match) -> dict[str, Any]:
    """The user fills in part of a system's profile, in their own words."""

    facet = _text(body, "facet").strip()
    if facet not in catalog.FACETS:
        raise MemoryInputError("Choose which part of the profile this fills in.")
    with open_store() as store:
        system = store.system(match.group("id"))
        if system is None:
            raise NotFound("That system is not known.")
        result = catalog.tell(Memory(store, agent=APP_AGENT), system, facet, _text(body, "text"))
    return {"message": f"Saved as your own words: {catalog.FACETS[facet].lower()} for {system['name']}.",
            "id": result.record.id}


def knowledge_ask(query, body, match) -> dict[str, Any]:
    """Ask agents to find out a missing part of a system's profile."""

    facet = _text(body, "facet").strip()
    label = catalog.FACETS.get(facet) or " ".join(_text(body, "label", required=False).split())[:120]
    if facet not in catalog.FACETS and not label:
        raise MemoryInputError("Say what agents should find out.")
    with open_store() as store:
        system = store.system(match.group("id"))
        if system is None:
            raise NotFound("That system is not known.")
        shown = catalog.profile(store, system, elsewhere=_elsewhere(store))
        detail = " ".join(_text(body, "detail", required=False).split())[:200]
        task_id = review.ask_to_find_out(Memory(store, agent=APP_AGENT), system, facet if facet in catalog.FACETS
                                         else "other", label, detail=detail, project_id=shown["main_project"])
    return {"message": f"Agents working with {system['name']} will be asked to find this out.", "id": task_id}


_catch_up_cache = _Cached(300)


def catch_up_list(query, body, match) -> dict[str, Any]:
    """Past sessions skipped as already covered, by folder; learning from them costs model calls."""

    from ..learning import catchup

    since = _date(query, "since")
    return {"groups": _catch_up_cache.get(("groups", since), lambda: catchup.groups(since=since)), "since": since}


def catch_up_estimate(query, body, match) -> dict[str, Any]:
    from ..learning import catchup

    return catchup.estimate(_text(body, "folder"), since=_body_date(body))


def catch_up_start(query, body, match) -> dict[str, Any]:
    """Mark a folder's skipped sessions to be learned, within the daily budget: the user's choice."""

    from ..learning import catchup

    from ..learning.state import LockBusy

    folder, since = _text(body, "folder"), _body_date(body)
    try:
        marked = catchup.catch_up(folder, since=since)
    except LockBusy:
        raise MemoryInputError("A learning run is in progress; try again when it finishes.") from None
    _catch_up_cache.clear()
    _waiting_count.stale()
    journal.record_standalone("settings", f"Catching up on {marked} past sessions in {folder}", outcome="catch up",
                              agent=APP_AGENT, details={"folder": folder, "since": since, "sessions": marked})
    return {"marked": marked, "message": f"Learning will read {marked} past session(s) from {folder}, "
                                         "within its daily limit."}


def _date(query: dict[str, list[str]], name: str) -> str | None:
    value = _one(query, name)
    if value is not None and not _DATE.fullmatch(value):
        raise MemoryInputError(f"{name} must be a date like 2026-08-13.")
    return value


def _body_date(body: dict[str, Any]) -> str | None:
    value = body.get("since")
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise MemoryInputError("since must be a date like 2026-08-13.")
    return value


def engine_path(backend: str):
    return _engines.get(backend, lambda: find_codex_cli() if backend == "codex-cli" else find_claude_cli())


def agent_status() -> list[dict[str, Any]]:
    return _agents.get("all", _compute_agents)


def _compute_agents() -> list[dict[str, Any]]:
    launch = server_launch()
    result = []
    from ..connected import is_connected

    shared = is_connected()
    for name in AGENT_NAMES:
        adapter = adapter_for(name)
        state = setup_state(adapter)
        checks: list[dict[str, Any]] = []
        if state == SetupState.CONFIGURED:
            try:
                checks = [asdict(check) for check in adapter.checks(launch)]
            except Exception as exc:
                checks = [{"name": f"{adapter.display_name} settings", "ok": False, "detail": str(exc), "fix": None}]
        elif note := setup_note(adapter, state, shared=shared):
            checks.append(asdict(note))
        result.append({"name": adapter.display_name, "key": name, "installed": state != SetupState.MISSING,
                       "setup": state, "ok": state != SetupState.MISSING and all(check["ok"] for check in checks),
                       "checks": checks})
    return result


def _period(store: Store, *, since: datetime) -> dict[str, Any]:
    moment = _iso(since)
    counts = store.event_counts(since=moment)
    usage = store.usage_counts(since=moment)
    recalls = usage.get("recall", {"count": 0, "with_results": 0})
    tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost_usd": 0.0}
    calls = 0
    for event in store.events(kinds=["learning"], since=moment, limit=1000):
        details = event["details"]
        calls += int(details.get("calls") or 0) + int((details.get("maintenance") or {}).get("calls") or 0)
        for usage_part in (details.get("usage") or {}, (details.get("maintenance") or {}).get("usage") or {}):
            for name in tokens:
                value = usage_part.get(name)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    tokens[name] += value
    return {
        "briefings": usage.get("briefing", {"count": 0})["count"],
        "briefing_hits": usage.get("briefing", {"with_results": 0})["with_results"],
        "recalls": recalls["count"], "recall_hits": recalls["with_results"],
        "saved": sum(count for (kind, outcome), count in counts.items()
                     if kind == "remember" and outcome in ("saved", "updated")),
        "learned": sum(count for (kind, outcome), count in counts.items()
                       if kind == "candidate" and outcome in KEPT_OUTCOMES),
        "rejected": counts.get(("candidate", "rejected"), 0),
        "changes": sum(count for (kind, _), count in counts.items() if kind == "change"),
        "runs": sum(count for (kind, _), count in counts.items() if kind == "learning"),
        "calls": calls,
        "tokens": tokens,
    }


def _daily(store: Store, *, now: datetime, shift: int) -> list[dict[str, Any]]:
    """The last two weeks, day by day: memories added and how often agents looked them up."""

    first = _local_midnight(now, shift) - timedelta(days=CHART_DAYS - 1)
    days: dict[str, dict[str, Any]] = {}
    for offset in range(CHART_DAYS):
        day = (first + timedelta(days=offset) + timedelta(minutes=shift)).date().isoformat()
        days[day] = {"day": day, "learner": 0, "agent": 0, "user": 0, "import": 0,
                     "briefings": 0, "briefing_hits": 0, "recalls": 0, "recall_hits": 0}
    for day, origin, count in store.daily_additions(since=_iso(first), shift_minutes=shift):
        if day in days:
            days[day][origin] += count
    for day, operation, count, hits in store.daily_usage(since=_iso(first), shift_minutes=shift):
        if day in days:
            if operation == "briefing":
                days[day]["briefings"] += count
                days[day]["briefing_hits"] += hits
            else:
                days[day]["recalls"] += count
                days[day]["recall_hits"] += hits
    return list(days.values())


def _health(learning: dict, agents: list, questions: int, updated: str | None = None) -> dict[str, Any]:
    """Whether KnowItAll2 is working, in plain words, with what to do about anything that is not."""

    items: list[dict[str, Any]] = []

    def add(level: str, text: str, action: dict | None = None, detail: str = "") -> None:
        # ``text`` is safe to show on a shared screen; reasons, errors and addresses go in ``detail``.
        items.append({"level": level, "text": text, "action": action, "detail": detail})

    if updated:
        # This window's code is older than what is set up now: it cannot judge the agents' settings.
        add("attention", f"KnowItAll2 was updated to {updated} while this window was open. Close this window and "
                         "open KnowItAll2 again to use the new version.",
            {"hint": "Close this window, then open KnowItAll2 from the Start menu or your applications menu."},
            detail=f"This window still runs {__version__}, so it does not check your agents' settings until it "
                   "is reopened.")

    if learning["enabled"] and not learning["engine_found"]:
        add("problem", f"Learning is on, but {learning['engine']} was not found on this computer, so nothing new "
                       "can be learned.", {"label": "Learning settings", "route": "#/learning"})
    last = learning["last_run"]
    if learning["enabled"] and last and last["outcome"] == "stopped":
        add("problem", "The last learning run stopped before it finished.",
            {"label": "See what happened", "route": "#/activity?group=learning"},
            detail=last["summary"].removeprefix("Learning stopped: "))
    for agent in agents:
        if agent.get("setup") == SetupState.PENDING:
            add("attention", f"KnowItAll2 setup is pending for {agent['name']}.",
                {"label": "Setup instructions", "hint": agent["checks"][0]["fix"]})
            continue
        failed = [check for check in agent["checks"] if not check["ok"]] if agent["installed"] else []
        if failed:
            # One line per agent, however many of its settings are off; the fix of the first says what to run.
            names = ", ".join(check["name"].removeprefix(agent["name"] + " ") for check in failed)
            fix = next((check["fix"] for check in failed if check.get("fix")), None)
            add("problem", f"{agent['name']} is not fully connected to KnowItAll2.",
                {"label": "How to fix", "hint": fix} if fix else None,
                detail="Settings that are off: " + names + ". " + " ".join(
                    f"{check['name']}: {check['detail']}" for check in failed))
    # Recorded problems are not counted here (decided 2026-12-07): almost all of them are hiccups KnowItAll2
    # handles by itself, and a count of them read as an alarm. What is actually wrong now is checked above
    # and below; the grouped log stays on the Activity page for troubleshooting.
    # Tidy-up falling behind (or its review runs not finishing) is a status of its daily allowance and is
    # shown on the Learning page only (decided 2026-12-07): it catches up by itself, so it is not a Needs-you.
    if not learning["enabled"]:
        add("attention", "Learning is off, so KnowItAll2 only knows what agents save on purpose.",
            {"label": "Learning settings", "route": "#/learning"})
    if questions:
        noun = "question is" if questions == 1 else "questions are"
        add("attention", f"{questions} {noun} waiting for you.", {"label": "Answer", "route": "#/questions"})
    if not any(agent["installed"] for agent in agents):
        add("attention", "No coding agent is connected to KnowItAll2 yet.", None)
    level = "problem" if any(item["level"] == "problem" for item in items) else (
        "attention" if items else "ok")
    headline = {"ok": "Everything is working", "attention": "Working, and a few things need you",
                "problem": "Something needs fixing"}[level]
    return {"level": level, "headline": headline, "items": items}


def _sharing() -> dict[str, Any] | None:
    """This computer's connection to a KnowItAll2 server, from its last sync (the page never waits on the server)."""

    from .. import connected

    connection = connected.load()
    if connection is None:
        return None
    status = connected.read_status()
    return {"address": connection.address, "agents": sorted(connection.keys),
            "last_success": status.get("last_success"), "problem": status.get("problem"),
            "problem_status": status.get("problem_status"), "problem_kind": status.get("problem_kind"),
            "stuck": connected.sync_stuck(status), "unsent": bool(status.get("unsent")),
            "unresolved_rejections": status.get("unresolved_rejections", 0), "set_aside": status.get("set_aside", 0)}


def _update_status() -> dict[str, Any] | None:
    try:
        from ..update_check import status

        return status()
    except Exception as exc:  # Home shows the rest whatever happens here
        journal.problem("app", f"could not read whether a new version is available: {exc}")
        return None


def _add_update_health(health: dict[str, Any], update: dict[str, Any] | None) -> None:
    """A new version to put in, an update going on, or one that did not work, in "Needs you"."""

    if not update or not update.get("installed"):
        return
    items = health["items"]
    now = {"label": "Update now", "update": "now"}   # the page posts {"now": true} to /api/update
    available, running, last = update.get("available"), update.get("running"), update.get("last")
    if running:
        items.append({"source": "update", "level": "attention", "action": None, "detail": "",
                      "text": "KnowItAll2 is putting in a new version now. This window reopens by itself when "
                              "it is done."})
    elif update.get("requested") and not update.get("confirm_locally") and available:
        items.append({"source": "update", "level": "attention", "action": None, "detail": "",
                      "text": f"Version {available} goes in as soon as learning finishes what it is doing.",
                      })
    elif update.get("cut_short"):
        items.append({"source": "update", "level": "problem", "action": {**now, "label": "Finish now"},
                      "detail": (last or {}).get("detail") or "",
                      "text": f"Putting in version {available} was cut short. KnowItAll2 finishes it by itself "
                              "within about an hour."})
    elif last and not last.get("ok") and available:
        items.append({"source": "update", "level": "problem", "action": {**now, "label": "Try again"},
                      "detail": last.get("detail") or "",
                      "text": f"KnowItAll2 could not put in version {available}."})
    elif available and update.get("waiting_for_codex"):
        items.append({"source": "update", "level": "attention", "action": now, "detail": (
            "Codex's settings can only be changed while it is closed. After a day the update goes in anyway, "
            "and then says what to do."),
            "text": f"Version {available} goes in by itself when Codex is closed."})
    elif available and not update.get("automatic"):
        items.append({"source": "update", "level": "attention", "action": now, "detail": "",
                      "text": f"KnowItAll2 {available} is available (this computer has {__version__})."})
    order = {"ok": 0, "attention": 1, "problem": 2}
    level = max([health["level"], *(item["level"] for item in items)], key=order.__getitem__)
    health["level"] = level
    health["headline"] = {"ok": "Everything is working", "attention": "Working, and a few things need you",
                          "problem": "Something needs fixing"}[level]


def update(query, body, match) -> dict[str, Any]:
    """Updates from the app: "Update now", or whether new versions go in by themselves."""

    from ..update_check import maybe_update, set_automatic, status

    if "automatic" in body:
        if not isinstance(body["automatic"], bool):
            raise MemoryInputError("automatic must be true or false.")
        try:
            set_automatic(body["automatic"])
        except OSError as exc:
            raise MemoryInputError(f"The choice could not be saved: {exc}") from None
    started = maybe_update(asked=True) if body.get("now") is True else None
    return {"started": started, "update": status()}


def _add_sharing_health(health: dict[str, Any], sharing: dict[str, Any] | None) -> None:
    if not sharing:
        return
    if sharing["problem_status"] == 401 or not sharing["agents"]:
        item = {"level": "problem", "action": {"label": "How to fix", "hint": (
            "Make a new join code on the server's page (Add an agent), then run: knowitall2 server connect "
            "<agent> --join-code <code>")}, "detail": "",
            "text": "The KnowItAll2 server no longer accepts this computer, so memories are not shared."}
    elif sharing.get("unresolved_rejections"):
        item = {"level": "attention", "action": {"label": "Review refused changes",
                "hint": "Run knowitall2 sync --rejections to inspect, correct, retry or dismiss them."}, "detail": "",
                "text": f"{sharing['unresolved_rejections']} local change(s) were refused by the server and need review."}
    elif sharing["problem"]:
        # Said as it is: only a sync that got no answer was "not reached" (review 2026-10-24, R3 group fix 4).
        stuck = bool(sharing.get("stuck"))
        # The address and the error go to the details: the line itself may be on a shared screen.
        if sharing.get("problem_kind") == "unreachable":
            text = ("The KnowItAll2 server could not be reached at the last try. "
                    "Memories saved here wait and are sent when it is back.")
            detail = f"Server: {sharing['address']}."
        else:
            text = "The last sync with the KnowItAll2 server did not work."
            detail = f"Server: {sharing['address']}. {sharing['problem']}"
        if stuck:
            text += (f" No sync has worked since {sharing['last_success']}." if sharing.get("last_success")
                     else " No sync has worked for over an hour.")
        item = {"level": "problem" if stuck else "attention", "text": text, "detail": detail, "action": {
            "label": "How to check", "hint": "Run knowitall2 sync to see the error, and knowitall2 doctor."}
            if stuck else None}
    elif sharing.get("set_aside"):
        item = {"level": "attention", "detail": "", "action": {"label": "What to do", "hint": (
            "Update KnowItAll2 on this computer; the rows are tried again at every sync.")},
                "text": f"{sharing['set_aside']} row(s) from the KnowItAll2 server are set aside until this computer "
                        "can use them."}
    else:
        return
    health["items"].append(item)
    order = {"ok": 0, "attention": 1, "problem": 2}
    level = max([health["level"], item["level"]], key=order.__getitem__)
    health["level"] = level
    health["headline"] = {"ok": "Everything is working", "attention": "Working, and a few things need you",
                          "problem": "Something needs fixing"}[level]


def _last_start() -> str | None:
    try:
        stamp = (data_home() / "learner" / "last-start").stat().st_mtime
    except OSError:
        return None
    return _iso(datetime.fromtimestamp(stamp, tz=timezone.utc))


def _shift_minutes(query: dict[str, list[str]]) -> int:
    """Minutes from UTC to the viewer's local time (the page sends getTimezoneOffset)."""

    offset = _integer(query, "tz") or 0
    return -max(-14 * 60, min(14 * 60, offset))


def _local_midnight(now: datetime, shift: int) -> datetime:
    local = now + timedelta(minutes=shift)
    return datetime(local.year, local.month, local.day, tzinfo=timezone.utc) - timedelta(minutes=shift)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _one(query: dict[str, list[str]], name: str) -> str | None:
    values = query.get(name)
    return values[0] if values and values[0] else None


def _integer(query: dict[str, list[str]], name: str) -> int | None:
    value = _one(query, name)
    if value is None:
        return None
    try:
        number = int(value)
    except ValueError:
        raise MemoryInputError(f"{name} must be a whole number.") from None
    if abs(number) > SQLITE_INTEGER_MAX:
        raise MemoryInputError(f"{name} is too large.")
    return number


ROUTES: list[tuple[str, str, Any]] = [
    ("GET", r"/api/ping", ping),
    ("GET", r"/api/overview", overview),
    ("GET", r"/api/feed", feed),
    ("GET", r"/api/trace", trace),
    ("GET", r"/api/activity", activity),
    ("GET", r"/api/problems", problems),
    ("POST", r"/api/problems/clear", problems_clear),
    ("POST", r"/api/doctor", doctor),
    ("POST", r"/api/update", update),
    ("GET", r"/api/memories", memories),
    ("GET", r"/api/projects", projects),
    ("GET", r"/api/memories/(?P<id>[A-Za-z0-9_.:-]{1,64})", memory_detail),
    ("POST", r"/api/memories/(?P<id>[A-Za-z0-9_.:-]{1,64})/(?P<action>forget|restore|confirm|correct)", memory_action),
    ("GET", r"/api/learning", learning),
    ("POST", r"/api/learning/settings", learning_settings),
    ("POST", r"/api/learning/helpers", learning_helpers),
    ("POST", r"/api/learning/run", learning_run),
    ("POST", r"/api/learning/waiting", learning_waiting),
    ("GET", r"/api/conversations", conversations_status),
    ("POST", r"/api/conversations/settings", conversations_settings),
    ("POST", r"/api/conversations/(?P<what>list|sources|plan)", conversations_read),
    ("POST", r"/api/conversations/delete", conversations_delete),
    ("GET", r"/api/did-it-help", did_it_help),
    ("GET", r"/api/questions", questions),
    ("POST", r"/api/questions/(?P<id>[A-Za-z0-9_-]{1,40})/answer", answer_question),
    ("GET", r"/api/inventory", inventory_home),
    ("GET", r"/api/inventory/(?P<id>(?:sys|obs)-[0-9a-f]{12})", inventory_record),
    ("POST", r"/api/inventory/assert", inventory_assert),
    ("GET", r"/api/knowledge", knowledge),
    ("GET", r"/api/knowledge/(?P<id>sys-[0-9a-f]{12})", knowledge_system),
    ("POST", r"/api/knowledge/(?P<id>sys-[0-9a-f]{12})/tell", knowledge_tell),
    ("POST", r"/api/knowledge/(?P<id>sys-[0-9a-f]{12})/ask", knowledge_ask),
    ("POST", r"/api/knowledge/(?P<id>sys-[0-9a-f]{12})/find-out", knowledge_find),
    ("GET", r"/api/learning/catch-up", catch_up_list),
    ("POST", r"/api/learning/catch-up/estimate", catch_up_estimate),
    ("POST", r"/api/learning/catch-up", catch_up_start),
    ("POST", r"/api/learning/news/(?P<id>n-[0-9a-f]{8})/anyway", learning_anyway),
]
