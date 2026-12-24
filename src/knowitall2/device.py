"""What this computer tells the KnowItAll2 server about itself, for the server's dashboard.

A connected computer sends a short report of what it is doing: the same
numbers its own app shows on Home (learning, its agents, today's work, what
needs the user, recent activity), at most every few minutes, during a sync
and from the app while it runs. The server keeps the latest report from
each agent's connection and shows them by computer. Reports hold nothing the
shared memory does not already hold except this computer's own activity, and
never a key. A server older than 0.14.0 has no place for them; the computer
then waits 15 minutes before offering one again, and nothing else changes.
"""

from __future__ import annotations

import json
import platform
from datetime import datetime, timedelta, timezone
from typing import Any

from . import __version__, journal
from .files import read_text, write_text_atomic

STATE_FILE = "report.json"
# At most one report this often from the same computer, whoever offers it (a sync, the app).
EVERY_SECONDS = 4 * 60
# A server that has no place for reports is asked again after this long (it may have been updated).
# (A computer is often updated minutes before its server, so not long.)
UNSUPPORTED_WAIT = timedelta(minutes=15)
RECENT_EVENTS = 30
MAX_BYTES = 200 * 1024


def snapshot() -> dict[str, Any]:
    """This computer's report: the app's Home numbers, dated, in its own time zone."""

    from .app import api

    offset = datetime.now().astimezone().utcoffset() or timedelta(0)
    overview = api.overview({"tz": [str(-int(offset.total_seconds() // 60))]}, {}, None)
    learning = dict(overview["learning"])
    report = {
        "computer": platform.node(),
        "system": f"{platform.system()} {platform.release()}".strip(),
        "version": __version__,
        "at": overview["now"],
        "utc_offset_minutes": int(offset.total_seconds() // 60),
        "health": overview["health"],
        "sharing": overview["sharing"],
        "learning": learning,
        "periods": overview["periods"],
        "memories": overview["memories"],
        "questions": overview["questions"],
        "questions_in_progress": overview["questions_in_progress"],
        "problems": [_problem_group(item) for item in overview["problems"]],
        "agents": overview["agents"],
        "recent": overview["recent"][:RECENT_EVENTS],
        "stages": overview["stages"],
        "daily": overview["daily"],
        "update": overview.get("update"),   # whether it is up to date, for "Update all computers"
    }
    if len(json.dumps(report, ensure_ascii=False).encode("utf-8")) > MAX_BYTES:
        # Long details first: the sentences on the page come from each event's summary.
        report["recent"] = [{key: value for key, value in event.items() if key != "details"} for event in report["recent"]]
    while report["recent"] and len(json.dumps(report, ensure_ascii=False).encode("utf-8")) > MAX_BYTES:
        report["recent"] = report["recent"][:len(report["recent"]) // 2]
    return report


def _problem_group(group: dict[str, Any]) -> dict[str, Any]:
    """One grouped problem for the server's page, with its newest example as at/source/message for older servers."""

    newest = (group.get("examples") or [{}])[0]
    return {**{name: group.get(name) for name in (
        "kind", "title", "meaning", "severity", "count", "first_at", "last_at", "recent")},
        "at": group.get("last_at"), "source": newest.get("source"), "message": newest.get("message")}


def due(*, now: datetime | None = None, force: bool = False) -> bool:
    """Whether a report should be sent now."""

    now = now or datetime.now(timezone.utc)
    state = _state()
    waiting = _moment(state.get("unsupported_at"))
    if waiting is not None and now - waiting < UNSUPPORTED_WAIT:
        return False
    if force:
        return True
    sent = _moment(state.get("sent_at"))
    return sent is None or (now - sent).total_seconds() >= EVERY_SECONDS


def send(remote: Any, *, force: bool = False) -> bool:
    """Send this computer's report when one is due; True when the server took it. Never raises."""

    from .remote import RemoteError

    if not hasattr(remote, "report") or not due(force=force):
        return False
    try:
        report = snapshot()
    except Exception as exc:  # the report is a convenience: it never breaks a sync
        journal.problem("report", f"could not put together this computer's report for the server: {exc}")
        return False
    try:
        answer = remote.report(report)
    except RemoteError as exc:
        if exc.status in (404, 405):
            _save(unsupported_at=_iso(datetime.now(timezone.utc)))   # an older server: ask again tomorrow
        return False
    except Exception as exc:
        journal.problem("report", f"could not send this computer's report to the server: {exc}")
        return False
    _save(sent_at=_iso(datetime.now(timezone.utc)), unsupported_at=None)
    try:
        from .update_check import note_request

        note_request(answer)   # "update now" from the server's dashboard, acted on by the next update check
    except Exception as exc:
        journal.problem("report", f"could not keep the server's request to update: {exc}")
    return True


def send_now(*, force: bool = False) -> bool:
    """Send a report with this computer's connection, if it has one (the app calls this every few minutes)."""

    from . import connected

    connection = connected.load()
    if connection is None:
        return False
    remote = connected.client_for(connection, None)
    return remote is not None and send(remote, force=force)


def _path():
    from .connected import folder

    return folder() / STATE_FILE


def _state() -> dict[str, Any]:
    try:
        found = json.loads(read_text(_path()))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _save(**fields: Any) -> None:
    state = _state()
    state.update(fields)
    try:
        _path().parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(_path(), json.dumps(state, indent=2) + "\n")
    except OSError:
        pass


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
