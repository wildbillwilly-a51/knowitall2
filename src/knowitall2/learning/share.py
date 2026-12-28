"""How much of the user's Claude use on this computer is KnowItAll2's own.

Dollars and tokens say little to someone on a subscription. A share does: of all the Claude work on this
computer, how much was KnowItAll2 learning.

Both sides are weighed the same way, by Anthropic's list prices, because tokens differ greatly in worth: a chat
mostly re-reads its own earlier text, which costs a twentieth of new text. KnowItAll2's calls come from the call
ledger, with the cost Claude Code reported. The user's chats come from the usage in Claude Code's session logs,
helper agents' included. No text is read from them beyond the usage lines, and none is kept.

What the share does not show: use on other computers or in the Claude app and website, the notes agents read, and
Codex, whose calls report no cost. It is not the plan's own meter, whose rules are not published; against
177 points of meter readings of 2026-12-24 to 28 the two moved together.

The logs hold gigabytes, so ``Reader`` keeps how far it read each one and the cost of each answer in
``learner/usage-share.db`` and reads only what is new. The file can be deleted; it is made again.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from ..paths import data_home
from . import ledger

DAYS = 7
KEPT_DAYS = 2 * DAYS + 1   # this week and the one before, with a day to spare; the call ledger keeps as much
BLOCK = 32 * 1024 * 1024

# Dollars per million tokens: input, output, cache read (Anthropic's price list, 2026-12-10). The first name found
# in the model's id counts, so newer names stand before the families they belong to; a family's own row, the
# current price, serves a model that is not listed yet. Writing to the cache costs 1.25 times the input for five
# minutes and twice for an hour.
PRICES = (
    ("fable-5-2", 8, 40, 0.20), ("fable-5-1", 10, 50, 0.25), ("claude-fable-5", 10, 50, 1.00),
    ("opus-5-6", 4, 20, 0.20), ("opus-5-5", 4, 20, 0.20), ("opus-5", 5, 25, 0.50), ("opus-4", 5, 25, 0.50),
    ("sonnet-5-6", 2, 10, 0.10), ("sonnet-5-5", 2, 10, 0.10), ("sonnet-5", 2, 10, 0.20), ("sonnet-4", 3, 15, 0.30),
    ("haiku-5", 0.10, 0.50, 0.01), ("haiku-4", 1, 5, 0.10),
    ("fable", 8, 40, 0.20), ("sonnet", 2, 10, 0.10), ("haiku", 0.10, 0.50, 0.01), ("opus", 4, 20, 0.20),
)
_DEFAULT = (4, 20, 0.20)


def cost(model: str, usage: dict[str, Any]) -> float:
    """What one answer would cost at list price, in dollars."""

    def count(source: Any, name: str) -> int:
        value = source.get(name) if isinstance(source, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0

    price_in, price_out, price_read = next((row[1:] for row in PRICES if row[0] in model), _DEFAULT)
    written = count(usage, "cache_creation_input_tokens")
    hour = min(written, count(usage.get("cache_creation"), "ephemeral_1h_input_tokens"))
    return (count(usage, "input_tokens") * price_in + (written - hour) * price_in * 1.25 + hour * price_in * 2
            + count(usage, "cache_read_input_tokens") * price_read
            + count(usage, "output_tokens") * price_out) / 1e6


def _answer(line: bytes) -> tuple[str, float, float] | None:
    """An assistant answer's id, moment and cost from one log line, or None for any other line."""

    if b'"usage"' not in line or b'"assistant"' not in line:
        return None
    try:
        item = json.loads(line)
        message = item["message"]
        if item.get("type") != "assistant" or not isinstance(message["usage"], dict):
            return None
        model = str(message.get("model") or "")
        if not message.get("id") or model == "<synthetic>":
            return None
        moment = datetime.fromisoformat(str(item["timestamp"]).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return f"{message['id']} {item.get('requestId') or ''}", moment.timestamp(), cost(model, message["usage"])
    except (ValueError, KeyError, TypeError):
        return None


def _logs(root: Path) -> Iterator[tuple[str, os.stat_result]]:
    """Every session log under ``root``, helper agents' included, with its size and time."""

    top = os.path.abspath(root)
    if sys.platform == "win32" and not top.startswith("\\\\"):
        top = "\\\\?\\" + top   # some projects' folders are longer than Windows' old limit
    for folder, _, names in os.walk(top):
        for name in names:
            if name.endswith(".jsonl"):
                path = os.path.join(folder, name)
                try:
                    yield path, os.stat(path)
                except OSError:
                    continue


class Reader:
    """The cost of the user's own Claude answers, kept from one count to the next."""

    def __init__(self, file: Path | None = None) -> None:
        self.file = file or data_home() / "learner" / "usage-share.db"

    def _open(self) -> sqlite3.Connection:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(self.file, timeout=10)

    def read(self, root: Path, *, now: datetime) -> list[tuple[float, float]]:
        """Read what the logs gained and return each answer of the last ``KEPT_DAYS`` as (moment, cost)."""

        try:
            return self._read(root, now)
        except sqlite3.DatabaseError as error:
            if isinstance(error, sqlite3.OperationalError):
                raise   # busy or no room: the next count tries again
            self.file.unlink(missing_ok=True)   # damaged: only a copy of what the logs say, so made again
            return self._read(root, now)

    def _read(self, root: Path, now: datetime) -> list[tuple[float, float]]:
        cutoff = (now - timedelta(days=KEPT_DAYS)).timestamp()
        with closing(self._open()) as base:
            base.executescript("CREATE TABLE IF NOT EXISTS logs (path TEXT PRIMARY KEY, offset INTEGER NOT NULL);"
                               "CREATE TABLE IF NOT EXISTS answers (id TEXT PRIMARY KEY, at REAL NOT NULL, "
                               "cost REAL NOT NULL) WITHOUT ROWID;")
            known = dict(base.execute("SELECT path, offset FROM logs"))
            seen = set()
            for path, stat in _logs(root):
                seen.add(path)
                offset = known.get(path, 0)
                if offset > stat.st_size:
                    offset = 0   # written anew
                if stat.st_mtime < cutoff or offset == stat.st_size:
                    continue
                with base:   # a log's answers and how far it was read are kept together
                    self._read_log(base, path, offset, cutoff)
            with base:
                base.executemany("DELETE FROM logs WHERE path = ?", [(path,) for path in known if path not in seen])
                base.execute("DELETE FROM answers WHERE at < ?", (cutoff,))
            return base.execute("SELECT at, cost FROM answers").fetchall()

    @staticmethod
    def _read_log(base: sqlite3.Connection, path: str, offset: int, cutoff: float) -> None:
        try:
            with open(path, "rb") as stream:
                stream.seek(offset)
                while lines := stream.readlines(BLOCK):
                    if not lines[-1].endswith(b"\n"):
                        lines.pop()   # still being written: read whole next time
                        if not lines:
                            break
                    # One answer stands on several lines, and again in a chat continued from another: counted
                    # once, at its first moment and its last (largest) usage.
                    base.executemany(
                        "INSERT INTO answers VALUES (?, ?, ?) ON CONFLICT (id) DO UPDATE SET "
                        "at = min(at, excluded.at), cost = max(cost, excluded.cost)",
                        [found for found in map(_answer, lines) if found and found[1] >= cutoff])
                    offset += sum(map(len, lines))
        except OSError:
            pass   # moved or locked: what was read so far counts, the rest is read next time
        base.execute("INSERT INTO logs VALUES (?, ?) ON CONFLICT (path) DO UPDATE SET offset = excluded.offset",
                     (path, offset))


def _own_calls(since: datetime) -> list[tuple[float, float, bool]]:
    """KnowItAll2's own Claude calls as (moment, cost, everyday). A call no purpose was recorded for is not
    everyday learning: experiments and one-off runs."""

    events = ledger.read(since - timedelta(days=1))
    purposes = {str(item.get("id")): item.get("purpose") for item in events if item.get("event") == "start"}
    found = []
    for item in events:
        spent = (item.get("usage") or {}).get("cost_usd") if isinstance(item.get("usage"), dict) else None
        moment = ledger._time(item)
        if moment is None or isinstance(spent, bool) or not isinstance(spent, (int, float)):
            continue
        found.append((moment.timestamp(), float(spent), bool(purposes.get(str(item.get("id"))))))
    return found


def share(*, root: Path | None = None, now: datetime | None = None, reader: Reader | None = None) -> dict[str, Any]:
    """KnowItAll2's part of the Claude use on this computer, in percent: the last 7 days (``week``) and the 7
    before (``before``), each ``{"learning", "other", "chats"}``; None for a week with no use to compare with."""

    from .transcripts import claude_code_log_root

    now = now or datetime.now(timezone.utc)
    chats = (reader or Reader()).read(root or claude_code_log_root(), now=now)
    own = _own_calls(now - timedelta(days=2 * DAYS))
    result: dict[str, Any] = {}
    for name, back in (("week", 0), ("before", 1)):
        end = (now - timedelta(days=DAYS * back)).timestamp()
        start = (now - timedelta(days=DAYS * (back + 1))).timestamp()
        theirs = sum(spent for at, spent in chats if start < at <= end)
        learning = sum(spent for at, spent, everyday in own if everyday and start < at <= end)
        other = sum(spent for at, spent, everyday in own if not everyday and start < at <= end)
        total = theirs + learning + other
        # With no chat to compare with, a share would read 100% and mean nothing.
        result[name] = {key: round(100 * value / total, 1) for key, value in
                        (("learning", learning), ("other", other), ("chats", theirs))} if theirs else None
    return result
