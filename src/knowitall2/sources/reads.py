"""The server's log of live reads (docs/live-reads-plan.md, 3a-2), and each link's read budget.

One line per read: when, which agent on which computer (as its key says, and the session it gave), which link and
lookup, how it ended (and at which step a refused one stopped), how much it returned and how long it took. Never
what was asked (the record, the window) or answered. It stays on the server, beside the links: it is not synced,
and it is kept for ``KEEP_DAYS`` days and at most ``KEEP_LINES`` lines.

The budget counts reads when they are admitted, before anything is sent, under a lock every process on the server
shares, so two reads at the same moment cannot both pass the last place.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .http import SourceError

LOG_FILE = "reads.jsonl"
ADMITTED_FILE = "reads-admitted.json"
LOCK_NAME = "reads.lock"
KEEP_DAYS, KEEP_LINES = 30, 5000
FIELDS = ("at", "link", "lookup", "agent", "computer", "connection", "session", "outcome", "stage", "items",
          "bytes", "ms")


def _folder() -> Path:
    from . import folder

    return folder()


def _lock() -> Any:
    from . import _FileLock

    return _FileLock(LOCK_NAME, wait=2.0)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _lines() -> list[dict[str, Any]]:
    try:
        text = (_folder() / LOG_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []   # no read yet; any other failure is raised, so the log is never written over as if empty
    found = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            found.append(entry)
    return found


def record(entry: dict[str, Any]) -> None:
    """Add one read to the log, keeping only its known fields, and drop what is too old or too much."""

    from . import _clean

    kept = {key: entry[key] for key in FIELDS if key in entry and entry[key] not in (None, "")}
    kept["at"] = kept.get("at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for key in ("agent", "computer", "connection", "session", "link", "lookup", "outcome", "stage"):
        if key in kept:
            kept[key] = _clean(" ".join(str(kept[key]).split()))[:80]
    oldest = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _lock() as lock:
        if not lock.held:
            raise OSError("the read log is busy")
        entries = [found for found in _lines() if str(found.get("at") or "") >= oldest] + [kept]
        entries = entries[-KEEP_LINES:]
        _write(_folder() / LOG_FILE, "".join(json.dumps(found, ensure_ascii=False) + "\n" for found in entries))


def recent(link_id: str | None = None, *, limit: int = 10, skip: int = 0) -> list[dict[str, Any]]:
    """The newest reads (of one link), newest first; ``skip`` pages back past the ones already shown."""

    found = list(reversed([entry for entry in _lines() if link_id is None or entry.get("link") == link_id]))
    skip = max(0, int(skip))
    return found[skip:skip + max(1, min(int(limit), 200))]


def counts(link_id: str) -> dict[str, int]:
    """How many reads of a link the log holds, by how they ended."""

    totals: dict[str, int] = {}
    for entry in _lines():
        if entry.get("link") == link_id:
            outcome = str(entry.get("outcome") or "unknown")
            totals[outcome] = totals.get(outcome, 0) + 1
    return totals


def admit(link_id: str, *, per_minute: int, per_hour: int, now: float | None = None) -> None:
    """Count one read of a link against its budget, or refuse it; counted before anything is sent."""

    now = time.time() if now is None else now
    path = _folder() / ADMITTED_FILE
    with _lock() as lock:
        if not lock.held:
            raise SourceError("The read budget is busy; ask again in a moment.")
        try:
            found = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            found = {}
        except (OSError, ValueError):
            # Never taken as an empty budget (and written over): the read waits until it can be counted.
            raise SourceError("The read budget could not be read; ask again later.") from None
        if not isinstance(found, dict):
            raise SourceError("The read budget could not be read; ask again later.")
        times = [stamp for stamp in found.get(link_id) or [] if isinstance(stamp, (int, float)) and now - stamp < 3600]
        if sum(1 for stamp in times if now - stamp < 60) >= per_minute:
            raise SourceError(f"This link was read {per_minute} times in the last minute; ask again in a minute.")
        if len(times) >= per_hour:
            raise SourceError(f"This link was read {per_hour} times in the last hour; ask again later.")
        times.append(now)
        found = {key: [stamp for stamp in value if isinstance(stamp, (int, float)) and now - stamp < 3600]
                 for key, value in found.items() if isinstance(value, list)}
        found[link_id] = times
        _write(path, json.dumps(found))
