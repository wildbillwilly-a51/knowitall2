"""The record conversation history is kept in: chats, their passages, and links from memories to passages.

``LocalHistory`` is the base, used on its own only in memory and by offline studies. What this computer keeps, when
the user turned it on, is ``conversation_store.Archive``, built on it.

The unit of capture is a complete, ordered snapshot of one branch. A repeated
prefix is free of writes. A changed prefix is never silently reinterpreted.
Only screened visible turns, receipts of saves and excerpts of failed commands may be inputs.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .conversation_log import LIVE, asks_not_to_record
from .learning import codex_store, transcripts
from .secrets import contains_secret, redact

_SCHEMA = """
CREATE TABLE IF NOT EXISTS history_scope(project TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS exclusions(family TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS conversations(
    id TEXT PRIMARY KEY, family TEXT NOT NULL, agent TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS entries(
    id TEXT PRIMARY KEY, chat TEXT NOT NULL REFERENCES conversations ON DELETE CASCADE,
    position INTEGER NOT NULL, point TEXT NOT NULL, role TEXT NOT NULL,
    at TEXT, body TEXT NOT NULL, UNIQUE(chat, point), UNIQUE(chat, position));
CREATE TABLE IF NOT EXISTS claims(
    memory TEXT PRIMARY KEY, source_deleted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS evidence(
    memory TEXT NOT NULL REFERENCES claims ON DELETE CASCADE,
    entry TEXT NOT NULL REFERENCES entries ON DELETE CASCADE,
    relation TEXT NOT NULL, PRIMARY KEY(memory, entry, relation));
"""

_OMIT = re.compile(r"<(?:pasted_content|artifact-view-context|system-reminder|attachment|image)\b|data:\S+;base64,", re.I)


def _id(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()


@dataclass(frozen=True)
class Source:
    agent: str
    session: str
    branch: str

    @property
    def family(self) -> str:
        if self.agent not in {"codex", "claude-code"} or not self.session or not self.branch:
            raise ValueError("Expected an agent, session and branch")
        return _id(self.agent, self.session)

    @property
    def chat(self) -> str:
        return _id(self.family, self.branch)

    def anchor(self, point: str) -> str:
        return _id(self.chat, point)


@dataclass(frozen=True)
class Entry:
    point: str
    role: str
    text: str
    at: str | None = None


_POINT = re.compile(r"(\d+):(\d+)(?::(receipt|failure))?")
_KINDS = (None, "receipt", "failure")


def order(point: str) -> int:
    """Where a passage stands in its chat, from its place in the log alone, so one found later goes in between."""

    match = _POINT.fullmatch(point)
    if match is None or int(match[1]) >= 1 << 42 or int(match[2]) >= 1 << 18:
        raise ValueError("Expected a numeric position and event index")
    return (int(match[1]) << 20) | (int(match[2]) << 2) | _KINDS.index(match[3])


def point_at(position: int) -> str:
    kind = _KINDS[position & 3]
    return f"{position >> 20}:{(position >> 2) & ((1 << 18) - 1)}" + (f":{kind}" if kind else "")


def _screen(entry: Entry) -> str:
    if entry.role not in {"user", "assistant", "receipt", "failure"}:
        raise ValueError("Unexpected history role")
    if entry.role == "receipt" and not re.fullmatch(r"k-[0-9a-f]{10}", entry.text):
        raise ValueError("Invalid receipt")
    order(entry.point)
    if entry.at is not None:
        if len(entry.at) > 40 or datetime.fromisoformat(entry.at).tzinfo is None:
            raise ValueError("Expected an offset-aware timestamp")
    if _OMIT.search(entry.text) or len(entry.text) > 100_000:
        return "[withheld]"
    text = redact(entry.text)
    return "[withheld]" if contains_secret(text) else text


class LocalHistory:
    """One explicitly created local file per project. Links reference external IDs only."""

    def __init__(self, project: str, directory: Path | None = None):
        if not project:
            raise ValueError("Missing project identity")
        scope = _id(project)
        path: str | Path = ":memory:"
        if directory is not None:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = directory / f"{scope}.history.sqlite"
            if path.is_symlink():
                raise ValueError("Refusing a linked database")
            if not path.exists():
                path.touch(mode=0o600, exist_ok=False)
        self.db = db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and ("history_scope" not in tables or
                           [r[0] for r in db.execute("SELECT project FROM history_scope")] != [scope]):
                raise ValueError("Unrecognized database or wrong project")
            db.executescript(_SCHEMA)
            with db:
                db.execute("INSERT OR IGNORE INTO history_scope VALUES(?)", (scope,))
        except BaseException:
            db.close()
            raise

    def close(self) -> None:
        self.db.close()

    def capture(self, source: Source, entries: list[Entry], *, consent: bool = False,
                excluded: bool = False) -> str | None:
        """Accept already selected input. A no-record decision outranks a stale writer."""
        if excluded:
            self.delete(source, with_knowledge=True)
            return None
        if consent is not True:
            return None
        if any((e.role == "user" and asks_not_to_record(e.text))
               or transcripts.live_read(e.text, e.text) for e in entries):
            self.delete(source, with_knowledge=True)
            return None
        if not entries:
            return None
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM exclusions WHERE family=?", (source.family,)).fetchone():
                return None
            db.execute("INSERT OR IGNORE INTO conversations VALUES(?,?,?)",
                       (source.chat, source.family, source.agent))
            prior = db.execute("SELECT point,role,at,body FROM entries WHERE chat=? ORDER BY position",
                               (source.chat,)).fetchall()
            if len(prior) > len(entries):
                raise ValueError("History is shorter than the captured branch")
            last = -1
            for pos, event in enumerate(entries):
                row = (event.point, event.role, event.at, _screen(event))
                if order(event.point) <= last:
                    raise ValueError("History is out of order")
                last = order(event.point)
                if pos < len(prior):
                    if tuple(prior[pos]) != row:
                        raise ValueError("History changed at an existing position")
                else:
                    db.execute("INSERT INTO entries VALUES(?,?,?,?,?,?,?)",
                               (source.anchor(event.point), source.chat, last, *row))
                    if event.role == "receipt":
                        db.execute("INSERT OR IGNORE INTO claims(memory) VALUES(?)", (event.text,))
                        db.execute("INSERT INTO evidence VALUES(?,?,'saved')",
                                   (event.text, source.anchor(event.point)))
        return source.chat

    def capture_log(self, path: Path, *, consent: bool = False) -> str | None:
        """Offline import of one authorized log. Refuse live-read histories including possible echoes."""
        if consent is not True:
            return None
        from . import conversation_log

        path = codex_store.canonical(path)
        before = codex_store.status(path)
        reading = conversation_log.read(path)
        source = Source(reading.agent, reading.session, path.name)
        if reading.gaps:
            raise ValueError("Invalid transcript entry")
        if before != codex_store.status(path):
            raise ValueError("Transcript changed during capture")
        excluded = (reading.excluded or reading.live or self.db.execute(
            "SELECT 1 FROM exclusions WHERE family=?", (source.family,)).fetchone() is not None)
        turns = [p.entry for p in reading.passages if p.entry.role != "failure"]
        if not excluded and not any(e.role == "user" for e in turns):
            return None
        turns = sorted(turns, key=lambda e: order(e.point))
        return self.capture(source, turns, consent=consent, excluded=excluded)

    def search(self, words: str, *, limit: int = 10) -> list[dict]:
        """Bounded literal matches. Never execute search text as a pattern or SQL."""
        if not words.strip():
            return []
        return [dict(r) for r in self.db.execute(
            """SELECT e.id,e.chat,c.agent,e.at,e.role,e.point,
                      substr(body,max(1,instr(lower(body),lower(?))-90),300) AS excerpt
               FROM entries e JOIN conversations c ON c.id=e.chat
               WHERE instr(lower(body),lower(?)) ORDER BY e.at DESC,e.id LIMIT ?""",
            (words, words, max(1, min(limit, 50))))]

    def context(self, anchor: str, radius: int = 1) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            """SELECT e.* FROM (SELECT e.*, row_number() OVER (ORDER BY e.position) AS place FROM entries origin
                                JOIN entries e ON origin.chat=e.chat WHERE origin.id=:anchor) e
               JOIN (SELECT count(*) AS place FROM entries origin JOIN entries e ON origin.chat=e.chat
                     WHERE origin.id=:anchor AND e.position<=origin.position) origin
               ON abs(e.place-origin.place)<=:radius ORDER BY e.position""",
            {"anchor": anchor, "radius": max(0, min(radius, 10))})]

    def link(self, memory: str, anchor: str, relation: str) -> None:
        """A save receipt records attribution. Only independent support counts for deletion."""
        if not re.fullmatch(r"k-[0-9a-f]{10}", memory):
            raise ValueError("Invalid memory id")
        if relation not in {"saved", "supports", "corrects", "mentions"}:
            raise ValueError("Unknown evidence relation")
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT role,body FROM entries WHERE id=?", (anchor,)).fetchone()
            if row and row["role"] == "receipt" and (relation != "saved" or memory != row["body"]):
                raise ValueError("A receipt only identifies its own save")
            if row and relation in {"supports", "corrects"} and row["body"] in {
                    "[withheld]", "[passage withheld]", LIVE}:
                raise ValueError("A withheld passage is not evidence")
            db.execute("INSERT OR IGNORE INTO claims(memory) VALUES(?)", (memory,))
            db.execute("INSERT OR IGNORE INTO evidence VALUES(?,?,?)", (memory, anchor, relation))

    def locate(self, source: Source, quote: str, start: tuple[int, int], end: tuple[int, int]) -> str | None:
        """Locate an exact quote within a learner's original half-open source range.

        A unique match locates the passage. Calling code must still judge whether
        it actually supports the memory. Never promote a receipt or a repeated quote.
        """
        if not quote.strip() or contains_secret(quote):
            return None
        found = []
        for row in self.db.execute(
                """SELECT id,point FROM entries WHERE chat=? AND role!='receipt'
                   AND body!='[withheld]' AND instr(body,?)>0""", (source.chat, quote)):
            if start <= tuple(map(int, row["point"].split(":")[:2])) < end:
                found.append(row["id"])
        return found[0] if len(found) == 1 else None

    def sources(self, memory: str) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            """SELECT e.id,e.chat,e.point,e.at,l.relation,c.source_deleted FROM claims c
               LEFT JOIN evidence l USING(memory) LEFT JOIN entries e ON e.id=l.entry
               WHERE c.memory=? ORDER BY e.at,e.position""", (memory,))]

    def delete(self, source: Source, *, with_knowledge: bool) -> list[str]:
        """Remove all local branches. Return orphaned claim IDs for reconciliation, never edit shared data."""
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO exclusions VALUES(?)", (source.family,))
            affected = db.execute(
                """SELECT memory,max(relation='supports') AS supported FROM evidence
                   JOIN entries e ON entry=e.id JOIN conversations c ON e.chat=c.id
                   WHERE family=? GROUP BY memory ORDER BY memory""", (source.family,)).fetchall()
            db.execute("DELETE FROM conversations WHERE family=?", (source.family,))
            orphans = []
            for memory, supported in affected:
                if with_knowledge and supported and not db.execute(
                        "SELECT 1 FROM evidence WHERE memory=? AND relation='supports'", (memory,)).fetchone():
                    db.execute("DELETE FROM claims WHERE memory=?", (memory,))
                    orphans.append(memory)
                else:
                    db.execute("UPDATE claims SET source_deleted=1 WHERE memory=?", (memory,))
        return orphans
