"""Persistent backend availability, shared by every native model consumer.

Availability is deliberately separate from session progress and call budgets.
A quota rejection says nothing about the transcript being learned.
"""

from __future__ import annotations

import json
import re
from functools import wraps
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..files import read_text, write_text_atomic
from ..paths import data_home
from ..secrets import redact
from .state import waiting_lock, LockBusy


def _path() -> Path:
    return data_home() / "learner" / "backend-availability.json"


def read() -> dict:
    try:
        value = json.loads(read_text(_path()))
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}


def active(backend: str, *, now: datetime | None = None) -> dict | None:
    now = now or datetime.now(timezone.utc)
    try:
        item = read().get(backend)
        return item if item and datetime.fromisoformat(item["retry_at"]) > now else None
    except (ValueError, KeyError, TypeError):
        # Damaged availability state must not silently unleash automatic calls.
        return {"reason": "backend availability state needs repair; restore learner/backend-availability.json from a valid copy",
                "retry_at": "unknown"}


def reset_time(envelope: dict, message: str, *, now: datetime | None = None) -> tuple[str, str]:
    """Use explicit reset metadata first; unknown resets get a labelled 15 minute probe interval."""
    now = now or datetime.now(timezone.utc)
    containers = [envelope]
    containers += [envelope[key] for key in ("error", "rate_limit", "rate_limit_info")
                   if isinstance(envelope.get(key), dict)]
    for source in containers:
        for key in ("retry_at", "reset_at", "resets_at", "resetsAt"):
            value = source.get(key)
            try:
                at = (datetime.fromtimestamp(value, timezone.utc) if isinstance(value, (int, float))
                      and not isinstance(value, bool) else datetime.fromisoformat(str(value).replace("Z", "+00:00")))
                if at.tzinfo is not None and at > now:
                    return at.astimezone(timezone.utc).isoformat(), f"backend {key}"
            except (ValueError, TypeError, OSError, OverflowError):
                pass
        seconds = source.get("retry_after")
        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and 0 < seconds <= 8 * 86400:
            return (now + timedelta(seconds=seconds)).isoformat(), "backend retry_after"
    # Claude's human-readable reset: "resets 4pm (America/Chicago)" or "resets Oct 21, 1pm (UTC)".
    found = re.search(r"resets\s+(?:(\w{3})\s+(\d{1,2}),?\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(([^)]+)\)", message, re.I)
    if found:
        month, day, hour, minute, meridiem, zone = found.groups()
        try:
            local = now.astimezone(timezone.utc if zone.upper() == "UTC" else ZoneInfo(zone))
            hour = int(hour) % 12 + (12 if meridiem.lower() == "pm" else 0)
            at = local.replace(hour=hour, minute=int(minute or 0), second=0, microsecond=0)
            if month:
                at = at.replace(month=datetime.strptime(month, "%b").month, day=int(day))
            if at <= local:
                at = at.replace(year=at.year + 1) if month else at + timedelta(days=1)
            if at - local <= timedelta(days=8):
                return at.astimezone(timezone.utc).isoformat(), "backend reset message"
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return (now + timedelta(minutes=15)).isoformat(), "fallback probe interval; reset unknown"


# What ``cover`` keeps on a pause: since when, the chats that wait, and what the user was asked and said.
_KEPT = ("since", "waiting", "asked", "answer", "answered_by", "answered_at", "told")
# A limit whose reset the service told is over an hour after it: a failure later than that is another limit.
_ENDED = timedelta(hours=1)


def goes_on(item: dict, now: datetime) -> bool:
    """Whether a failure at ``now`` belongs to the pause ``item``, so that what the user answered about it holds.
    Without a told end (signed out, a timeout) it goes on until a call works, whenever the next one is tried."""

    told = str(item.get("reset_source") or "").startswith("backend")
    return not told or now - datetime.fromisoformat(item["retry_at"]) <= _ENDED


def _same_pause(previous: dict, now: datetime, *, told: bool = False) -> dict:
    """What goes on when a paused engine fails again. A limit that ended is another one: the user's answer was about
    that one, so it is asked again. So is a limit with a ``told`` reset met long after the retry of a pause of
    another kind was due (a timeout before a week away)."""

    try:
        ended = told and now - datetime.fromisoformat(previous["retry_at"]) > _ENDED if previous else True
        if ended or not goes_on(previous, now):
            return {"since": now.isoformat()}
        return {"since": previous["at"], **{name: previous[name] for name in _KEPT if name in previous}}
    except (KeyError, TypeError, ValueError):
        return {"since": now.isoformat()}


def note(backend: str, error) -> None:
    now = datetime.now(timezone.utc)
    with waiting_lock(_path().with_suffix(".lock")):
        data = read()
        previous = data.get(backend, {})
        kept = _same_pause(previous, now, told=str(error.reset_source or "").startswith("backend"))
        attempts = int(previous.get("attempts", 0)) + 1
        retry_at = error.retry_at or (now + timedelta(minutes=min(60, 2 * 2 ** min(attempts - 1, 5)))).isoformat()
        if error.reset_source and error.reset_source.startswith("fallback"):
            retry_at = (now + timedelta(minutes=min(360, 15 * 2 ** min(attempts - 1, 5)))).isoformat()
        data[backend] = {**kept, "reason": redact(str(error))[:300], "category": error.category,
                         "retry_at": retry_at,
                         "reset_source": error.reset_source or "transient probe interval",
                         "at": now.isoformat(), "attempts": attempts}
        write_text_atomic(_path(), json.dumps(data, indent=2) + "\n")


def before_call(extractor) -> None:
    from .extractor import ExtractionError
    item = active(extractor.name)
    if item:
        if getattr(extractor, "retry_backend_once", False):
            extractor.retry_backend_once = False
            return
        raise ExtractionError(f"{extractor.name} paused until {item['retry_at']}: {item['reason']}",
                              blocking=True, category="cooldown", attempted=False)


def clear(backend: str, *, started: datetime | None = None) -> None:
    if backend not in read():
        return
    with waiting_lock(_path().with_suffix(".lock")):
        data = read()
        if backend in data and (started is None or datetime.fromisoformat(data[backend]["at"]) <= started):
            del data[backend]
            write_text_atomic(_path(), json.dumps(data, indent=2) + "\n")


def guarded(call):
    """All production model calls pass here, including exploration and upkeep; each is written to the call
    ledger (``ledger``), and its id left on the engine as ``last_attempt`` for the caller's budget entry.

    The engine says how far a call got in ``launch``: None until it starts its process, "starting" just before,
    "confirmed" once the process ran (answered or timed out), "none" when it could not start.

    A call made for a budget (its ledger ``origin``, other than the user's) is reserved before it starts
    (``budget``) and settled when it ends, so a run stopped midway never loses what it spent. One that cannot be
    reserved is not made.
    """
    @wraps(call)
    def invoke(extractor, *args, **kwargs):
        from . import budget, ledger
        from .extractor import ExtractionError, run_bounded
        from .state import chargeable
        # Injected runners are isolated simulations, unless a test explicitly enables the gate.
        enabled = getattr(extractor, "check_availability", extractor._runner is run_bounded)
        # Nothing of an earlier call may be taken for this one's (a refused call reports no usage).
        extractor.last_usage, extractor.launch, extractor.last_attempt = None, None, None
        extractor.resolved_model = None
        if enabled:
            try:
                before_call(extractor)
            except ExtractionError as exc:
                extractor.last_attempt = ledger.deferred(reason=str(exc), category=exc.category,
                                                         backend=extractor.name)
                raise
            extractor.last_attempt = ledger.start(extractor)
        origin = ledger.current().get("origin")
        reserved = enabled and isinstance(origin, str) and bool(origin) and origin != "user"
        if reserved:
            try:
                budget.reserve(extractor.last_attempt, origin)
            except budget.ReservationFailed as failed:
                ledger.end(extractor.last_attempt, extractor, outcome="blocked", category="budget", launch="none")
                raise ExtractionError(f"the call could not be counted toward its budget, so it was not made: {failed}",
                                      blocking=True, category="budget", attempted=False) from None
        started = datetime.now(timezone.utc)
        try:
            result = call(extractor, *args, **kwargs)
        except ExtractionError as exc:
            # A local budget can reopen at rollover or when another reservation
            # settles as complimentary. Recheck it without pausing the provider.
            if enabled and exc.blocking and exc.category not in ("cooldown", "budget"):
                try:
                    note(extractor.name, exc)
                except (OSError, LockBusy, ValueError, TypeError, KeyError):
                    from .. import journal
                    journal.problem("availability", "could not save the backend pause; work remains pending")
            if enabled:
                ledger.end(extractor.last_attempt, extractor, outcome="blocked" if exc.blocking else "failed",
                           category=exc.category, launch=launch_state(extractor))
            if reserved:
                budget.settle(extractor.last_attempt, charged=chargeable(exc))
            raise
        except BaseException as exc:
            if enabled:
                ledger.end(extractor.last_attempt, extractor, outcome="error", category=type(exc).__name__,
                           launch=launch_state(extractor))
            if reserved and launch_state(extractor) == "none":
                # Stopped before the engine started: nothing ran. Otherwise it may have, and stays counted.
                budget.settle(extractor.last_attempt, charged=False)
            raise
        if enabled:
            try:
                clear(extractor.name, started=started)
            except (OSError, LockBusy, ValueError, TypeError, KeyError):
                pass  # a valid model result must survive bookkeeping contention
            ledger.end(extractor.last_attempt, extractor, outcome="ok", category="ok", launch=launch_state(extractor))
        if reserved:
            budget.settle(extractor.last_attempt, charged=True)
        return result
    return invoke


def launch_state(extractor) -> str:
    """Whether the engine's process ran: confirmed, none (never started), or unknown (it may have)."""
    state = getattr(extractor, "launch", None)
    if state == "confirmed":
        return "confirmed"
    if state == "starting":
        return "unknown"
    return "none"
