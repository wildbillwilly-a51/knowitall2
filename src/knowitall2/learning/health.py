"""Small local observations for health notices delivered by the chat hooks."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..files import is_file, read_text, write_text_atomic
from ..paths import data_home
from . import moments
from .state import LearnerSettings, RunLock

STALE_MAINTENANCE = timedelta(days=3)
RECENT_SYNC_ATTEMPT = timedelta(hours=1)
LEARNER_START_GRACE = timedelta(minutes=30)
LEARNING_WARNING_AGE = timedelta(hours=36)
LEARNING_OBSERVATION_MAX_AGE = timedelta(days=1)


@dataclass(frozen=True)
class Notice:
    topic: str
    incident: str
    started: str
    text: str
    recovered: bool = False
    blocked: bool = False


def _folder() -> Path:
    return moments.learner_dir() / "health"


def delivery_lock() -> RunLock:
    return RunLock(_folder() / "delivery.lock")


def _read(name: str) -> dict:
    try:
        value = json.loads(read_text(_folder() / name))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(name: str, value: dict) -> None:
    write_text_atomic(_folder() / name, json.dumps(value) + "\n")


def _time(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc)
        except (OverflowError, ValueError):
            pass
    return None


def observe_maintenance(*, now: datetime, ready: int, budget_left: int | None, pressure: bool | None,
                        blocked: bool, worked: bool, growing_at_cap: bool = False) -> None:
    """Record a measurement by the computer holding the maintenance lease; no other may call this.

    A reviewer block and queue pressure are separate incidents with separate evidence. A block opens when a run
    stops or all its calls fail, and clears only when a review settled at least one target (``worked``) or no
    work is ready. A run with no calls left, or whose answers settled nothing, leaves it open. Pressure is a
    measurement of the queue, so each lease holder observation sets or clears it; ``pressure`` None means the
    measurement could not tell (a gap in the daily trend), which leaves it as it was. The notice shows the
    block while one is open.
    """
    previous = _read("maintenance.json")
    stamp = now.isoformat()
    if "blocked_since" in previous or "pressure_since" in previous:
        blocked_since, pressure_since = _time(previous.get("blocked_since")), _time(previous.get("pressure_since"))
    else:  # written by an earlier version: one incident with its kind
        started = _time(previous.get("started"))
        blocked_since = started if previous.get("issue") == "blocked" else None
        pressure_since = started if previous.get("issue") == "pressure" else None
    if ready and blocked:
        blocked_since = blocked_since or now
    elif worked or not ready:
        blocked_since = None
    if pressure is None and ready:
        growing_at_cap = previous.get("growing_at_cap") is True and pressure_since is not None
    else:
        pressure_since = (pressure_since or now) if ready and pressure else None
    issue = "blocked" if blocked_since else "pressure" if pressure_since else None
    started = blocked_since or pressure_since
    _write("maintenance.json", {
        "at": stamp, "ready": ready, "budget_left": budget_left, "issue": issue,
        "started": started.isoformat() if started else None, "growing_at_cap": growing_at_cap,
        "blocked_since": blocked_since.isoformat() if blocked_since else None,
        "pressure_since": pressure_since.isoformat() if pressure_since else None,
    })


def maintenance_status(now: datetime | None = None) -> dict | None:
    """Tidy-up's state as last measured on this computer, for the app; None when there is no recent measurement.

    Only the computer holding the maintenance lease measures it (``observe_maintenance``). Falling behind is a
    status of the daily allowance, not a failure, so it lives here and not in the problem log: ``behind_since``
    is when the queue pressure began, and ``growing_at_cap`` says the queue grew while tidy-up's own daily
    calls were used up (raising that allowance is the remedy).
    """
    now = now or datetime.now(timezone.utc)
    saved = _read("maintenance.json")
    observed = _time(saved.get("at"))
    if observed is None or observed > now + timedelta(minutes=5) or now - observed >= STALE_MAINTENANCE:
        return None
    if "blocked_since" in saved or "pressure_since" in saved:
        blocked, behind = _time(saved.get("blocked_since")), _time(saved.get("pressure_since"))
    else:  # written by an earlier version: one incident with its kind
        started = _time(saved.get("started"))
        blocked = started if saved.get("issue") == "blocked" else None
        behind = started if saved.get("issue") == "pressure" else None
    ready, left = saved.get("ready"), saved.get("budget_left")
    return {
        "at": observed.isoformat(), "ready": ready if type(ready) is int else None,
        "calls_left": left if type(left) is int and left >= 0 else None,
        "blocked_since": blocked.isoformat() if blocked else None,
        "behind_since": behind.isoformat() if behind else None,
        "growing_at_cap": bool(behind) and saved.get("growing_at_cap") is True,
    }


def observe_publication(*, now: datetime, refused: int, overridden: int) -> None:
    """How the lease holder's last maintenance turn ended on the server (review finding F5): changes it refused
    or kept newer versions over open an incident; a turn whose changes were all accepted closes it."""

    previous = _read("publication.json")
    unpublished = refused + overridden
    since = (_time(previous.get("since")) or now) if unpublished else None
    _write("publication.json", {"at": now.isoformat(), "refused": refused, "overridden": overridden,
                                "since": since.isoformat() if since else None})


def _publication_notice(now: datetime) -> tuple[Notice | None, datetime | None]:
    saved = _read("publication.json")
    observed, since = _time(saved.get("at")), _time(saved.get("since"))
    if observed is None or observed > now:
        return None, None
    if since is None:
        return None, observed
    refused, overridden = saved.get("refused"), saved.get("overridden")
    parts = [*([f"the server refused {refused}"] if type(refused) is int and refused else []),
             *([f"another computer's newer versions replaced {overridden}"] if type(overridden) is int and overridden
               else [])]
    return Notice("publication", "publication:" + since.isoformat(), since.isoformat(),
                  f"Of the changes KnowItAll2 maintenance made in its last turn, {' and '.join(parts) or 'some'} "
                  "did not reach the shared memory, so other computers plan without them. The refused ones are "
                  "set aside on the computer that runs maintenance: review them with `knowitall2 sync --rejections` "
                  "there."), None


def _ready_label(ready: object) -> str:
    if type(ready) is int and ready >= 0:
        return f"{ready} saved {'memory is' if ready == 1 else 'memories are'} ready for review"
    return "saved memories may be waiting for review"


def observe_learning(*, now: datetime, waiting: int, oldest: float | None, resumed_oldest: float | None,
                     budget_left: int, blocked: bool, incomplete: bool = False) -> None:
    """Publish the aggregate age of final learning from a background sweep."""
    previous = _read("learning.json")
    start = _time(previous.get("started"))
    cutoff = (now - LEARNING_WARNING_AGE).timestamp()
    overdue = oldest is not None and oldest <= cutoff
    uncertain = incomplete or (resumed_oldest is not None and resumed_oldest <= cutoff)
    if overdue and start is None:
        start = now
    elif not overdue and not uncertain:
        start = None
    _write("learning.json", {"at": now.isoformat(), "waiting": waiting, "oldest": oldest,
                             "budget_left": budget_left, "blocked": blocked,
                             "started": start.isoformat() if start else None, "uncertain": uncertain})


def _learning_notice(now: datetime) -> tuple[Notice | None, datetime | None]:
    saved = _read("learning.json")
    observed = _time(saved.get("at"))
    if observed is None or not timedelta(0) <= now - observed <= LEARNING_OBSERVATION_MAX_AGE:
        return None, None
    start = _time(saved.get("started"))
    waiting, oldest = saved.get("waiting"), saved.get("oldest")
    if start is None:
        return None, observed if type(waiting) is int and saved.get("uncertain") is False else None
    if type(waiting) is not int or waiting < 1 or type(oldest) not in (int, float):
        return None, None
    age = observed.timestamp() - oldest
    if not LEARNING_WARNING_AGE.total_seconds() <= age:
        return None, None
    chats = "one chat is" if waiting == 1 else f"{waiting} chats are"
    budget = saved.get("budget_left")
    if saved.get("blocked"):
        detail = " The last learning sweep reported a problem."
    elif budget == 0:
        detail = " The background learning allowance was full."
    else:
        detail = ""
    text = (f"KnowItAll2 learning is falling behind: {chats} waiting for final review, and the oldest had "
            f"waited {int(age // 3600)} hours at the last check.{detail} Recent facts and corrections may "
            "still be provisional. Check `knowitall2 doctor` and `knowitall2 learn --status` before proposing catch-up.")
    return Notice("learning", "learning:" + start.isoformat(), start.isoformat(), text), None


def _maintenance_notice(now: datetime) -> tuple[Notice | None, datetime | None]:
    saved = _read("maintenance.json")
    observed = _time(saved.get("at"))
    if observed is None or observed > now:
        return None, None
    ready = _ready_label(saved.get("ready"))
    if now - observed >= STALE_MAINTENANCE or saved.get("issue") == "blocked":
        from . import cover
        from .state import load_settings

        if out := cover.main_engine_out(load_settings(), now=now):
            if not out["late"]:
                return None, None   # it waits for the main engine, as intended
            since = out["since"].isoformat()
            return Notice("maintenance", "engine:" + since, since,
                          f"KnowItAll2 has not tidied up its memories since {since[:10]}, because {out['name']}, its "
                          f"main engine, cannot run. {cover.main_engine_help(out)}"), None
    if now - observed >= STALE_MAINTENANCE:
        try:
            last_start = _time(read_text(moments.learner_dir() / "last-start").strip())
        except OSError:
            last_start = None
        if (last_start and last_start > observed and now - last_start >= LEARNER_START_GRACE
                and not RunLock().busy()):
            return Notice("maintenance", "stale:" + observed.isoformat(), observed.isoformat(),
                          "KnowItAll2 hasn't recorded a maintenance check in at least three days, even after "
                          "a newer learner start. The current backlog is unknown. Inspect `knowitall2 doctor` "
                          "and `knowitall2 activity --problems` for the cause."), None
        return None, None
    start = _time(saved.get("started"))
    issue = saved.get("issue")
    if issue is None and type(saved.get("ready")) is int:
        return None, observed
    if start is None or issue not in ("blocked", "pressure"):
        return None, None
    if issue == "blocked":
        text = (f"KnowItAll2 maintenance couldn't finish a review run, and {ready}. "
                "Some outdated or duplicate records may take longer to review. Check what stopped the run with "
                "`knowitall2 activity --problems` on the computer that runs maintenance.")
    else:
        left = saved.get("budget_left")
        budget = f" The ordinary rolling allowance has {left} calls left." if type(left) is int and left >= 0 else ""
        cause = ("The queue grew while it was at the limit across three daily checks."
                 if saved.get("growing_at_cap") is True else "Some ready work has been waiting for more than three days.")
        text = (f"KnowItAll2 maintenance is falling behind, and {ready}. {cause}{budget} "
                "Some outdated or duplicate records may take longer to review. Use `knowitall2 doctor` on the "
                "computer that runs maintenance to check the queue and capacity before proposing catch-up.")
    return Notice("maintenance", "maintenance:" + start.isoformat(), start.isoformat(), text, blocked=issue == "blocked"), None


def _sync_notice(now: datetime) -> tuple[Notice | None, datetime | None]:
    from .. import connected

    status = connected.read_status()
    if not status.get("problem"):
        return None, _time(status.get("last_success"))
    first = _time(status.get("failing_since"))
    last = _time(status.get("last_attempt"))
    if (first is None or last is None or not timedelta(0) <= now - last <= RECENT_SYNC_ATTEMPT
            or (last - first).total_seconds() < connected.STUCK_SECONDS):
        return None, None
    reason = {"unreachable": " This computer couldn't reach shared memory.",
              "refused": " The server refused this computer's sync requests.",
              "data": " This computer couldn't use the server's sync response.",
              "store": " This computer couldn't complete sync with its local store."}.get(str(status.get("problem_kind")), "")
    return Notice("sync", "sync:" + first.isoformat(), first.isoformat(),
                  (f"KnowItAll2 sync has failed on this computer across attempts spanning at least an hour.{reason} "
                   "Recent changes may be missing on other computers or here. Check `knowitall2 server status`.")), None


def unseen(settings: LearnerSettings, chat: str, *, now: datetime | None = None) -> list[Notice]:
    """Select new issues profile-wide. Send a recovery to the chat that received its issue."""
    now = now or datetime.now(timezone.utc)
    checks = []
    if settings.enabled:
        checks.append(("learning", *_learning_notice(now)))
    if settings.enabled and settings.maintenance_calls_per_day:
        checks.append(("maintenance", *_maintenance_notice(now)))
        checks.append(("publication", *_publication_notice(now)))
    if is_file(data_home() / "server" / "connection.json"):
        checks.append(("sync", *_sync_notice(now)))
    if not checks:
        return []
    delivered = _read("delivered.json")
    notices = []
    for topic, active, healthy_at in checks:
        previous = delivered.get(topic)
        previous = previous if isinstance(previous, dict) else {}
        if active is not None and (active.incident != previous.get("incident")
                                   or (active.blocked and not previous.get("blocked"))):
            notices.append(active)
        elif active is None and healthy_at is not None and previous.get("chat") == chat and not previous.get("recovered"):
            started = _time(previous.get("started"))
            incident = previous.get("incident")
            if started and started < healthy_at <= now and isinstance(incident, str):
                description = {
                    "learning": "KnowItAll2's latest learning check cleared the earlier final-review warning.",
                    "maintenance": "KnowItAll2's latest maintenance check cleared the earlier warning.",
                    "publication": "KnowItAll2's latest maintenance turn reached the shared memory in full.",
                    "sync": "KnowItAll2 shared memory has synced successfully again.",
                }[topic]
                notices.append(Notice(topic, incident, started.isoformat(), description, recovered=True))
    return notices


def mark_delivered(notices: list[Notice], chat: str) -> None:
    delivered = _read("delivered.json")
    for notice in notices:
        delivered[notice.topic] = {"incident": notice.incident, "started": notice.started,
                                   "chat": chat, "recovered": notice.recovered, "blocked": notice.blocked}
    _write("delivered.json", delivered)
