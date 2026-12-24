"""The computers connected to the server, and what each last reported about itself (``knowitall2.device``).

Each agent's connection sends its computer's report; the dashboard shows one
entry per computer, from its connections' newest report. Reports are kept
as sent, checked only for shape and size: the dashboard escapes everything it
shows.

The dashboard also asks computers to update: a request names one
computer, or every computer, and goes back to it in the answer to its next
report. A computer acts on each request once, and only by putting in the
next version of its own release repository (``knowitall2.update_check``):
the server never names what to install.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import Any

from ..store import Store
from . import later

MAX_REPORT_BYTES = 256 * 1024
# A computer whose agents checked in this recently is shown as active.
ACTIVE_SECONDS = 15 * 60
# A request to update is answered to computers that report within this long; later, it is forgotten.
REQUEST_SECONDS = 7 * 24 * 3600
# What a computer reports is only shown, never trusted: a version is used only when it looks like one.
_VERSION = re.compile(r"\d{1,4}(\.\d{1,4}){1,3}")


class ReportError(ValueError):
    """The report was not one the server keeps."""


def save(store: Store, connection_id: str, report: object, *, now: str) -> None:
    if not isinstance(report, dict):
        raise ReportError("send {\"report\": {...}}")
    text = json.dumps(report, ensure_ascii=False)
    if len(text.encode("utf-8")) > MAX_REPORT_BYTES:
        raise ReportError("the report is too large")
    with store.transaction():
        store.connection.execute(
            "INSERT INTO server_reports (connection_id, at, report) VALUES (?, ?, ?) "
            "ON CONFLICT(connection_id) DO UPDATE SET at = excluded.at, report = excluded.report",
            (connection_id, now, text),
        )


def device_id(computer: str) -> str:
    return "dev-" + hashlib.sha256(computer.encode("utf-8")).hexdigest()[:12]


def computers(store: Store, *, now: str) -> list[dict[str, Any]]:
    """One entry per computer: its agents, when it last checked in, and its newest report (without the details)."""

    found = [_summary(entry, now=now) for entry in _grouped(store)]
    _judge_updates(store, found, now=now)
    return found


def computer(store: Store, identifier: str, *, now: str) -> dict[str, Any] | None:
    """One computer with its whole newest report, or None."""

    entries = _grouped(store)
    found = [_summary(entry, now=now) for entry in entries]
    _judge_updates(store, found, now=now)
    for entry, item in zip(entries, found):
        if entry["id"] == identifier:
            item["report"] = entry["report"]
            return item
    return None


def updates(computers_found: list[dict[str, Any]]) -> dict[str, Any]:
    """How many computers can be asked to check for an update."""

    return {"requestable": sum(_requestable(item["update"]) for item in computers_found)}


def _requestable(update: dict[str, Any]) -> bool:
    return update["installed"] and not update["running"] and not update["request"]


def request_update(store: Store, identifier: str | None, *, by: str, now: str) -> dict[str, Any]:
    """Ask one computer (by its dashboard id), or every computer (None), to update at its next report."""

    name = None
    if identifier is not None:
        entry = next((entry for entry in _grouped(store) if entry["id"] == identifier), None)
        if entry is None:
            raise ReportError("That computer is not connected to this server.")
        name = entry["name"]
    request = {"id": "upd-" + secrets.token_hex(8), "computer": name, "requested_by": str(by)[:80],
               "requested_at": now}
    with store.transaction():
        store.connection.execute(
            "DELETE FROM server_update_requests WHERE requested_at < ?", (later(now, seconds=-REQUEST_SECONDS),))
        store.connection.execute(
            "INSERT INTO server_update_requests (id, computer, requested_by, requested_at) VALUES (?, ?, ?, ?)",
            (request["id"], name, request["requested_by"], now))
    return request


def report_request(store: Store, computer_name: str, report: dict[str, Any], *, now: str) -> dict[str, Any] | None:
    """Only updater-capable clients receive a request, until they acknowledge its id."""

    return _waiting_request(store, computer_name, _update(report, []), now=now)


def _waiting_request(store: Store, computer_name: str, update: dict[str, Any], *, now: str) -> dict[str, Any] | None:
    if not update["installed"]:
        return None
    request = _pending_request(store, computer_name, now=now)
    if request and request["request"] not in update["acted"]:
        return request
    return None


def _pending_request(store: Store, computer_name: str | None, *, now: str) -> dict[str, Any] | None:
    """The newest request to update this computer, for the answer to its report; None when there is none."""

    row = store.connection.execute(
        "SELECT id, requested_by, requested_at FROM server_update_requests "
        "WHERE (computer IS NULL OR computer = ?) AND requested_at >= ? ORDER BY requested_at DESC, rowid DESC LIMIT 1",
        (computer_name, later(now, seconds=-REQUEST_SECONDS)),
    ).fetchone()
    if row is None:
        return None
    return {"request": row["id"], "at": row["requested_at"], "by": row["requested_by"]}


def _grouped(store: Store) -> list[dict[str, Any]]:
    rows = store.connection.execute(
        "SELECT c.id, c.name, c.agent, c.computer, c.version, c.created_at, c.last_seen_at, r.at AS reported_at, "
        "r.report FROM server_connections c LEFT JOIN server_reports r ON r.connection_id = c.id "
        "WHERE c.removed_at IS NULL ORDER BY c.created_at",
    ).fetchall()
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = row["computer"] or row["name"]
        entry = groups.setdefault(name, {"id": device_id(name), "name": name, "agents": [], "report": None,
                                         "reported_at": None})
        entry["agents"].append({"id": row["id"], "name": row["name"], "agent": row["agent"],
                                "version": row["version"], "created_at": row["created_at"],
                                "last_seen_at": row["last_seen_at"]})
        if row["report"] and (entry["reported_at"] is None or row["reported_at"] > entry["reported_at"]):
            try:
                report = json.loads(row["report"])
            except ValueError:
                continue
            entry["report"], entry["reported_at"] = report, row["reported_at"]
    return sorted(groups.values(), key=lambda entry: entry["name"].casefold())


def _summary(entry: dict[str, Any], *, now: str) -> dict[str, Any]:
    seen = [agent["last_seen_at"] for agent in entry["agents"] if agent["last_seen_at"]]
    last_seen = max(seen) if seen else None
    report = entry["report"] or {}
    learning = report.get("learning") or {}
    health = report.get("health") or {}
    stages = report.get("stages") or {}
    versions = sorted({agent["version"] for agent in entry["agents"] if agent["version"]})
    return {
        "id": entry["id"],
        "name": entry["name"],
        "agents": entry["agents"],
        "last_seen_at": last_seen,
        "active": bool(last_seen and later(last_seen, seconds=ACTIVE_SECONDS) >= now),
        "versions": versions,
        "reported_at": entry["reported_at"],
        "system": report.get("system"),
        "learning": {
            "enabled": learning.get("enabled"), "engine": learning.get("engine"), "running": learning.get("running"),
            "now": learning.get("now"), "last_run": _event_brief(learning.get("last_run")),
            "engine_found": learning.get("engine_found"),
        } if report else None,
        "waiting": (stages.get("waiting") or {}) if report else None,
        "today": _today(report),
        "needs_you": [item.get("text") for item in health.get("items") or [] if isinstance(item, dict)][:5],
        "problem": any(isinstance(item, dict) and item.get("level") == "problem" for item in health.get("items") or []),
        "latest": _event_brief((report.get("recent") or [None])[0]),
        "update": _update(report, versions),
    }


def _update(report: dict[str, Any], versions: list[str]) -> dict[str, Any]:
    """What a computer said about its updates, kept to what the dashboard shows."""

    found = report.get("update") if isinstance(report.get("update"), dict) else {}
    last = found.get("last") if isinstance(found.get("last"), dict) else None
    running = found.get("running") if isinstance(found.get("running"), dict) else None
    version = _version(report.get("version"))
    if version is None:
        listed = [value for value in map(_version, versions) if value]
        version = max(listed, key=_key) if listed else None
    return {
        "version": version,
        "available": _version(found.get("available")),
        "checked_at": bool(found.get("checked_at")),
        "check_failed": bool(found.get("reason")),
        "automatic": found.get("automatic") if isinstance(found.get("automatic"), bool) else None,
        "running": bool(running),
        "confirm_locally": found.get("confirm_locally") is True,
        "last": {name: last.get(name) for name in ("at", "ok", "from", "to", "why", "detail")} if last else None,
        "acted": [item for item in found.get("acted") or [] if isinstance(item, str)][:5]
        if isinstance(found.get("acted"), list) else [],
        "reported": bool(found),
        "installed": found.get("installed") is True,
    }


def _judge_updates(store: Store, found: list[dict[str, Any]], *, now: str) -> None:
    """Use each computer's own release channel to show availability and outstanding requests."""

    for item in found:
        update = item["update"]
        version, available = update["version"], update["available"]
        update["behind"] = bool(version and available and _key(version) < _key(available))
        update["request"] = _waiting_request(store, item["name"], update, now=now)


def _version(value: object) -> str | None:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else None


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) if part.isdigit() else 0 for part in str(version).split("."))


def _today(report: dict[str, Any]) -> dict[str, Any] | None:
    stages = report.get("stages")
    if not isinstance(stages, dict):
        return None
    agents, learns = stages.get("agents") or {}, stages.get("learns") or {}
    remembers, helps = stages.get("remembers") or {}, stages.get("helps") or {}
    return {
        "projects": list(agents.get("projects") or [])[:10],
        "working_now": list(agents.get("working_now") or [])[:10],
        "chats_read": learns.get("chats", 0),
        "added": remembers.get("added", 0),
        "looked_up": (helps.get("briefing_hits") or 0) + (helps.get("search_hits") or 0),
    }


def _event_brief(event: object) -> dict[str, Any] | None:
    if not isinstance(event, dict):
        return None
    return {name: event.get(name) for name in ("at", "kind", "outcome", "agent", "summary")}
