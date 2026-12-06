"""The computers connected to the server, and what each last reported about itself (``knowitall2.device``).

Each agent's connection sends its computer's report; the dashboard shows one
entry per computer, from its connections' newest report. Reports are kept
as sent, checked only for shape and size: the dashboard escapes everything it
shows.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..store import Store
from . import later

MAX_REPORT_BYTES = 256 * 1024
# A computer whose agents checked in this recently is shown as active.
ACTIVE_SECONDS = 15 * 60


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

    return [_summary(entry, now=now) for entry in _grouped(store)]


def computer(store: Store, identifier: str, *, now: str) -> dict[str, Any] | None:
    """One computer with its whole newest report, or None."""

    for entry in _grouped(store):
        if entry["id"] == identifier:
            found = _summary(entry, now=now)
            found["report"] = entry["report"]
            return found
    return None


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
    }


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
