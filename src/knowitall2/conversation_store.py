"""Conversation history as this computer keeps it: one local file, off until the user turns it on.

``history/history.sqlite`` in the data home holds the screened passages of the user's Claude Code and Codex chats and
links from memories to the passages that support them. It is plain SQLite in the user's own profile, protected as the
agents' own logs are. It is not part of the memory database: it is never synced, exported, backed up with it, put in
diagnostics, or readable through a server's dashboard.

Each log has its own progress row, written in one transaction with its passages, so an interrupted pass leaves either
both or neither. A passage's id comes from its chat and its place in the log, so reading a log again, compressed or
archived, gives the same ids. Branches of a chat copy its earlier messages; a copy is kept once (``members`` says
which chats hold it) and never counts as a second source.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from .conversation_log import LIVE, Reading
from .conversations import LocalHistory, Source, _id, _screen, order, point_at
from .learning import codex_store
from .learning.log_identity import path_key
from .paths import data_home

SCOPE = "this computer"
WITHHELD = ("[withheld]", "[passage withheld]", LIVE)
QUOTE_CHARACTERS = 600
# After the size limit removes old chats it leaves this share free, so the next pass does not remove some again.
_ROOM = 0.9
_WORD = re.compile(r"\w+")
_DELETE_NATIVE = "DELETE FROM entries WHERE id IN (SELECT entry FROM members WHERE native=?)"

_ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS chats(
    chat TEXT PRIMARY KEY REFERENCES conversations ON DELETE CASCADE, path TEXT NOT NULL, session TEXT NOT NULL,
    folder TEXT, first_at TEXT, last_at TEXT, live INTEGER NOT NULL DEFAULT 0, gaps INTEGER NOT NULL DEFAULT 0,
    partial INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS chat_projects(
    chat TEXT NOT NULL REFERENCES conversations ON DELETE CASCADE, project TEXT NOT NULL,
    PRIMARY KEY(chat, project)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS members(
    chat TEXT NOT NULL REFERENCES conversations ON DELETE CASCADE, position INTEGER NOT NULL,
    entry TEXT NOT NULL REFERENCES entries ON DELETE CASCADE, native TEXT,
    PRIMARY KEY(chat, position)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS members_entry ON members(entry);
CREATE INDEX IF NOT EXISTS members_native ON members(native) WHERE native IS NOT NULL;
CREATE TABLE IF NOT EXISTS logs(
    path TEXT PRIMARY KEY, name TEXT NOT NULL, family TEXT, session TEXT, agent TEXT, chat TEXT,
    size INTEGER NOT NULL, modified REAL NOT NULL, read_to INTEGER NOT NULL, digest TEXT NOT NULL,
    terms TEXT NOT NULL, state TEXT NOT NULL, last_at TEXT, at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS logs_family ON logs(family);
CREATE INDEX IF NOT EXISTS logs_name ON logs(name);
CREATE TABLE IF NOT EXISTS removed(native TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS support(
    memory TEXT NOT NULL, family TEXT NOT NULL, session TEXT NOT NULL, agent TEXT NOT NULL, entry TEXT NOT NULL,
    native TEXT, relation TEXT NOT NULL, at TEXT, quote TEXT NOT NULL DEFAULT '', exact INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(memory, family, relation, entry)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS support_family ON support(family);
CREATE INDEX IF NOT EXISTS support_entry ON support(entry);
CREATE INDEX IF NOT EXISTS evidence_entry ON evidence(entry);
CREATE TABLE IF NOT EXISTS deletions(
    family TEXT PRIMARY KEY, agent TEXT NOT NULL, session TEXT NOT NULL, knowledge INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS asked(
    family TEXT PRIMARY KEY, session TEXT NOT NULL, settled INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS forgotten(session TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS vouched(
    memory TEXT NOT NULL, session TEXT NOT NULL, at TEXT NOT NULL, how TEXT NOT NULL,
    PRIMARY KEY(memory, session, at, how)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS vouched_session ON vouched(session);
CREATE TABLE IF NOT EXISTS withheld(native TEXT NOT NULL, family TEXT NOT NULL, PRIMARY KEY(native, family)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS erased(
    memory TEXT PRIMARY KEY, at TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0, family TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS notes(name TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(body, content='entries', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS words_added AFTER INSERT ON entries BEGIN
    INSERT INTO words(rowid, body) VALUES (new.rowid, new.body); END;
CREATE TRIGGER IF NOT EXISTS words_removed AFTER DELETE ON entries BEGIN
    INSERT INTO words(words, rowid, body) VALUES ('delete', old.rowid, old.body); END;
"""


def folder() -> Path:
    return data_home() / "history"


def archive_path() -> Path:
    return folder() / "history.sqlite"


def exists() -> bool:
    return archive_path().is_file()


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def moment(value: str | None) -> datetime | None:
    try:
        found = datetime.fromisoformat(value) if value else None
    except ValueError:
        return None
    return found if found is not None and found.tzinfo is not None else None


class Archive(LocalHistory):
    """This computer's history file. Every change is one transaction."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or archive_path()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValueError("Refusing a linked history file")
        new = not self.path.exists()
        if new:
            self.path.touch(mode=0o600)
        self.db = db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            if new or self.path.stat().st_size == 0:
                # Set before the first table: freed pages can then go back to the disk without renumbering rows.
                db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA cache_size=-32000")
            from .conversations import _SCHEMA

            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            scope = _id(SCOPE)
            if tables and ("history_scope" not in tables or
                           [row[0] for row in db.execute("SELECT project FROM history_scope")] != [scope]):
                raise ValueError("This is not a conversation history file")
            if "words" not in tables:
                db.executescript("BEGIN;" + _SCHEMA + _ARCHIVE_SCHEMA + "COMMIT;")
                with db:
                    db.execute("INSERT OR IGNORE INTO history_scope VALUES(?)", (scope,))
            self._secure_index()
        except BaseException:
            db.close()
            raise

    def __enter__(self) -> "Archive":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _secure_index(self) -> None:
        """Deleted words leave the search index at once (SQLite 3.42 and later); before that it is rebuilt."""

        self._index_forgets = True
        try:
            if self.db.execute("SELECT v FROM words_config WHERE k='secure-delete'").fetchone() is None:
                with self.db:
                    self.db.execute("INSERT INTO words(words, rank) VALUES ('secure-delete', 1)")
        except sqlite3.OperationalError:
            self._index_forgets = False

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _reclaim(self) -> None:
        """After a deletion: nothing of the text is left in the index, and freed space goes back to the disk."""

        if not self._index_forgets:
            with self.db:
                self.db.execute("INSERT INTO words(words) VALUES ('rebuild')")
        self.db.execute("PRAGMA incremental_vacuum").fetchall()

    # --- Keeping --------------------------------------------------------------------------------------------------

    def progress(self, path: Path) -> sqlite3.Row | None:
        """How far this log was read, also when its file has since moved to another folder."""

        row = self.db.execute("SELECT * FROM logs WHERE path=?", (path_key(path),)).fetchone()
        if row is not None:
            return row
        for row in self.db.execute("SELECT * FROM logs WHERE name=? ORDER BY at DESC", (path.name,)):
            if not codex_store.exists(row["path"]):
                return row
        return None

    def keep(self, reading: Reading, *, size: int, modified: float, terms: str,
             allowed: Callable[[str | None], bool], projects: Iterable[str] = (), cutoff: str | None = None,
             now: datetime | None = None) -> str:
        """Store what is new in a log and how far it was read, together. Returns the log's state:

        "kept"; "blocked" (the user asked not to record the chat, or deleted it); "expired" (older than history is
        kept); or "nothing" (no words of the user's that may be kept).
        """

        path, key = reading.path, path_key(reading.path)
        family = Source(reading.agent, reading.session, path.name).family
        gone = False
        # Screened before the file is locked: it is most of the work, and nobody else should wait for it.
        earlier = self.progress(path)
        known = self._held(earlier["chat"]) if earlier is not None and earlier["chat"] else {}
        ready = {} if reading.excluded or self.is_blocked(family) else {
            passage.entry.point: _screened(passage.entry) for passage in reading.passages
            if order(passage.entry.point) not in known and allowed(passage.entry.at)}
        with self._write() as db:
            if db.execute("SELECT 1 FROM deletions WHERE family=?", (family,)).fetchone():
                return "blocked"   # being deleted: that work takes its text, its links and this log
            self._note_saved(db, reading)
            before = self.progress(path)
            chat = before["chat"] if before is not None and before["family"] == family else None
            state = "kept"
            if reading.excluded or db.execute("SELECT 1 FROM exclusions WHERE family=?", (family,)).fetchone():
                if reading.excluded and (not self.is_blocked(family) or self._asked(db, family)):
                    self._withhold(db, family, reading)
                gone = self._drop_family(db, family, block=True)
                chat, state = None, "blocked"
            elif cutoff and reading.last_at and _before(reading.last_at, cutoff):
                state = "expired"
            else:
                chat = self._branch(db, reading, before, family)
                if not self._append(db, reading, chat, family, allowed=allowed, projects=projects, ready=ready):
                    chat, state = None, "nothing"
            if before is not None and before["path"] != key:
                db.execute("DELETE FROM logs WHERE path=?", (before["path"],))
            db.execute(
                "INSERT OR REPLACE INTO logs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, path.name, family, reading.session, reading.agent, chat, size, modified, reading.end,
                 reading.digest, terms, state, reading.last_at, _utc(now or datetime.now(timezone.utc))))
        if gone:
            self._reclaim()
        return state

    def _branch(self, db: sqlite3.Connection, reading: Reading, before: sqlite3.Row | None, family: str) -> str:
        """The chat this log goes on with, or a new branch when its earlier part is not what was stored."""

        if before is not None and before["chat"] and before["family"] == family:
            if reading.known_digest == before["digest"]:
                return before["chat"]
        name = reading.path.name
        if before is None and db.execute("SELECT 1 FROM logs WHERE family=? AND path<>?",
                                         (family, path_key(reading.path))).fetchone():
            # The same chat's log in a second folder, both still there.
            name = f"{name}@{hashlib.sha256(path_key(reading.path).encode()).hexdigest()[:8]}"
        wanted, number = name, 1
        while db.execute("SELECT 1 FROM conversations WHERE id=?",
                         (Source(reading.agent, reading.session, wanted).chat,)).fetchone():
            number += 1
            wanted = f"{name}~{number}"
        return Source(reading.agent, reading.session, wanted).chat

    def _append(self, db: sqlite3.Connection, reading: Reading, chat: str, family: str, *,
                allowed: Callable[[str | None], bool], projects: Iterable[str], ready: dict[str, str | None]) -> bool:
        held = self._held(chat)
        partial = False
        fresh = []
        for passage in reading.passages:
            position = order(passage.entry.point)
            if position in held:
                continue
            if not allowed(passage.entry.at):
                partial = True
                continue
            native = _id(passage.native)[:32] if passage.native else None
            if native and db.execute("SELECT 1 FROM removed WHERE native=? UNION ALL SELECT 1 FROM withheld WHERE native=?",
                                     (native, native)).fetchone():
                continue
            fresh.append((position, passage.entry, native))
        if not held and not any(entry.role == "user" for _, entry, _ in fresh):
            return False
        db.execute("INSERT OR IGNORE INTO conversations VALUES(?,?,?)", (chat, family, reading.agent))
        db.execute(
            "INSERT INTO chats VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(chat) DO UPDATE SET path=excluded.path, "
            "last_at=excluded.last_at, live=excluded.live, gaps=excluded.gaps, partial=excluded.partial",
            (chat, str(reading.path), reading.session, reading.folders[0] if reading.folders else None,
             reading.first_at, reading.last_at, reading.live, reading.gaps, partial))
        for project in projects:
            db.execute("INSERT OR IGNORE INTO chat_projects VALUES(?,?)", (chat, project))
        for position, entry, native in fresh:
            body = ready[entry.point] if entry.point in ready else _screened(entry)
            if body is None:
                continue
            copied = db.execute(
                "SELECT e.id FROM members m JOIN entries e ON e.id=m.entry WHERE m.native=? AND e.body=? LIMIT 1",
                (native, body)).fetchone() if native else None
            anchor = copied["id"] if copied else self._add(db, chat, position, entry, body)
            db.execute("INSERT INTO members VALUES(?,?,?,?)", (chat, position, anchor, native))
            if entry.role == "receipt" and not copied:
                relation = "supports" if entry.point in reading.known else "saved"
                db.execute("INSERT OR IGNORE INTO claims(memory) VALUES(?)", (body,))
                db.execute("INSERT OR IGNORE INTO evidence VALUES(?,?,?)", (body, anchor, relation))
                db.execute("INSERT OR IGNORE INTO support(memory,family,session,agent,entry,relation,at) "
                           "VALUES(?,?,?,?,?,?,?)",
                           (body, family, reading.session, reading.agent, anchor, relation, entry.at))
        return True

    def _held(self, chat: str) -> dict[int, str]:
        return {row["position"]: row["entry"]
                for row in self.db.execute("SELECT position, entry FROM members WHERE chat=?", (chat,))}

    @staticmethod
    def _add(db: sqlite3.Connection, chat: str, position: int, entry: Any, body: str) -> str:
        anchor = _id(chat, entry.point)
        db.execute("INSERT INTO entries VALUES(?,?,?,?,?,?,?)",
                   (anchor, chat, position, entry.point, entry.role, entry.at, body))
        return anchor

    # --- Finding --------------------------------------------------------------------------------------------------

    def find(self, words: str, *, project: str | None = None, agent: str | None = None, since: str | None = None,
             until: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        """Passages that hold the words, best first: all of them, or, when no passage does, any of them."""

        terms = list(dict.fromkeys(word.casefold() for word in _WORD.findall(words)))[:20]
        if not terms:
            return []
        where, values = ["e.role IN ('user','assistant','failure')"], []
        if project:
            where.append("EXISTS (SELECT 1 FROM members m JOIN chat_projects p ON p.chat=m.chat "
                         "WHERE m.entry=e.id AND p.project=?)")
            values.append(project)
        if agent:
            where.append("c.agent=?")
            values.append(agent)
        if since:
            where.append("e.at>=?")
            values.append(since)
        if until:
            where.append("e.at<?")
            values.append(until)
        for joiner in (" ", " OR "):
            rows = self.db.execute(
                "SELECT e.id, e.chat, c.agent, e.at, e.role, e.body, h.session, h.folder FROM words "
                "JOIN entries e ON e.rowid=words.rowid JOIN conversations c ON c.id=e.chat "
                "LEFT JOIN chats h ON h.chat=e.chat "
                f"WHERE words MATCH ? AND {' AND '.join(where)} ORDER BY words.rank, e.at DESC LIMIT ?",
                (joiner.join(f'"{term}"' for term in terms), *values, max(1, min(limit, 50)))).fetchall()
            if rows or len(terms) == 1:
                break
        found = []
        for row in rows:
            item = dict(row)
            item["excerpt"] = _excerpt(item.pop("body"), terms)
            found.append(item)
        return found

    def resolve(self, wanted: str) -> str | None:
        """A passage's full id from the start of it that agents are shown (``p-…``)."""

        start = wanted.strip().casefold().removeprefix("p-")
        if not re.fullmatch(r"[0-9a-f]{10,64}", start):
            return None
        rows = self.db.execute("SELECT id FROM entries WHERE id>=? AND id<? LIMIT 2", (start, start + "g")).fetchall()
        return rows[0]["id"] if len(rows) == 1 else None

    def around(self, anchor: str, *, before: int = 3, after: int = 3, chat: str | None = None) -> list[dict[str, Any]]:
        """The passages around one, in the order of its chat, including those it shares with a branch."""

        row = self.db.execute("SELECT chat, position FROM members WHERE entry=? ORDER BY chat=? DESC LIMIT 1",
                              (anchor, chat or "")).fetchone()
        if row is None:
            return []
        select = ("SELECT e.id, m.chat, c.agent, e.at, e.role, e.body, m.position FROM members m "
                  "JOIN entries e ON e.id=m.entry JOIN conversations c ON c.id=m.chat WHERE m.chat=? "
                  "AND e.role IN ('user','assistant','failure','receipt')")
        earlier = self.db.execute(f"{select} AND m.position<=? ORDER BY m.position DESC LIMIT ?",
                                  (row["chat"], row["position"], max(0, min(before, 30)) + 1)).fetchall()
        later = self.db.execute(f"{select} AND m.position>? ORDER BY m.position LIMIT ?",
                                (row["chat"], row["position"], max(0, min(after, 30)))).fetchall()
        return [dict(item) for item in [*reversed(earlier), *later]]

    def about(self, chat: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT h.*, c.agent, c.family FROM chats h JOIN conversations c ON c.id=h.chat "
                              "WHERE h.chat=?", (chat,)).fetchone()
        if row is None:
            return None
        return {**dict(row), "projects": [item[0] for item in self.db.execute(
            "SELECT project FROM chat_projects WHERE chat=? ORDER BY project", (chat,))]}

    def conversations(self, *, limit: int = 50, project: str | None = None) -> list[dict[str, Any]]:
        """The chats kept here, latest first, each with the user's first words in it."""

        rows = self.db.execute(
            "SELECT h.session, c.agent, c.family, min(h.first_at) AS first_at, max(h.last_at) AS last_at, "
            "h.folder, max(h.partial) AS partial, max(h.gaps) AS gaps, "
            "(SELECT count(*) FROM members m JOIN conversations b ON b.id=m.chat WHERE b.family=c.family) AS passages, "
            "(SELECT substr(e.body,1,160) FROM members m JOIN entries e ON e.id=m.entry WHERE m.chat=h.chat "
            " AND e.role='user' ORDER BY m.position LIMIT 1) AS begins "
            "FROM chats h JOIN conversations c ON c.id=h.chat "
            + ("WHERE EXISTS (SELECT 1 FROM chat_projects p WHERE p.chat=h.chat AND p.project=?) " if project else "")
            + "GROUP BY c.family ORDER BY last_at DESC LIMIT ?",
            ((project,) if project else ()) + (max(1, min(limit, 500)),)).fetchall()
        return [dict(row) for row in rows]

    # --- Links ----------------------------------------------------------------------------------------------------

    def support(self, memory: str, *, anchor: str | None, family: str, session: str, agent: str, quote: str,
                at: str | None, relation: str = "supports", exact: bool = True) -> None:
        """What supports a memory: the passage, and its words, which stay when the passage has expired.

        ``exact`` is False when the quote stands in several places and which one was meant is not known.
        """

        from .secrets import contains_secret, redact

        text = redact(" ".join(quote.split()))[:QUOTE_CHARACTERS]
        if contains_secret(text):
            text = ""
        with self._write() as db:
            if db.execute("SELECT 1 FROM exclusions WHERE family=?", (family,)).fetchone():
                return
            native = None
            if anchor:
                row = db.execute("SELECT m.native, e.body FROM entries e JOIN members m ON m.entry=e.id WHERE e.id=? LIMIT 1",
                                 (anchor,)).fetchone()
                if row is None or row["body"] in WITHHELD:
                    anchor = None
                else:
                    native = row["native"]
                    db.execute("INSERT OR IGNORE INTO claims(memory) VALUES(?)", (memory,))
                    db.execute("INSERT OR IGNORE INTO evidence VALUES(?,?,?)", (memory, anchor, relation))
            db.execute("INSERT OR REPLACE INTO support VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (memory, family, session, agent, anchor or "", native, relation, at, text, exact))

    def place(self, family: str, quote: str, start: int, end: int) -> list[str]:
        """The passages of a chat, within a range of its log, that hold a quote, whatever its spacing."""

        wanted = " ".join(quote.split()).casefold()
        if not wanted:
            return []
        rows = self.db.execute(
            "SELECT DISTINCT e.id, e.body FROM members m JOIN entries e ON e.id=m.entry JOIN conversations c "
            "ON c.id=m.chat WHERE c.family=? AND m.position>=? AND m.position<? AND e.role IN "
            "('user','assistant','failure') ORDER BY m.position", (family, start << 20, (end + 1) << 20)).fetchall()
        return [row["id"] for row in rows if row["body"] not in WITHHELD
                and wanted in " ".join(row["body"].split()).casefold()]

    def supports(self, memories: Sequence[str]) -> list[dict[str, Any]]:
        """Every kept link of these memories, oldest first, with whether its passage can still be opened."""

        found = []
        for memory in memories:
            found += [dict(row) for row in self.db.execute(
                "SELECT s.*, e.id IS NOT NULL AS opens, e.body FROM support s LEFT JOIN entries e ON e.id=s.entry "
                "WHERE s.memory=? ORDER BY s.at, s.entry", (memory,))]
        return found

    def source_deleted(self, memory: str) -> bool:
        row = self.db.execute("SELECT source_deleted FROM claims WHERE memory=?", (memory,)).fetchone()
        return bool(row and row[0])

    def held_by(self, family: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.execute("SELECT * FROM logs WHERE family=? ORDER BY path", (family,))]

    def family_of(self, session: str) -> list[tuple[str, str, str]]:
        """The chats a session id, or the start of one, names: (family, agent, session)."""

        if len(session) < 6:
            return []
        rows = self.db.execute("SELECT DISTINCT family, agent, session FROM logs WHERE family IS NOT NULL AND "
                               "family NOT IN (SELECT family FROM exclusions) AND "
                               "substr(session,1,?)=? ORDER BY session LIMIT 5", (len(session), session)).fetchall()
        return [tuple(row) for row in rows]

    def is_blocked(self, family: str) -> bool:
        return self.db.execute("SELECT 1 FROM exclusions WHERE family=?", (family,)).fetchone() is not None

    # --- Deleting and limits --------------------------------------------------------------------------------------

    def linked_memories(self, family: str) -> dict[str, dict[str, Any]]:
        """Each memory linked to a chat: how, and whether another chat supports it on its own.

        A passage a branch copied is the same source, so it does not count as another.
        """

        anchors = self._passages_of(self.db, family)
        natives = {row[0] for row in self.db.execute(
            "SELECT DISTINCT m.native FROM members m JOIN conversations c ON c.id=m.chat "
            "WHERE c.family=? AND m.native IS NOT NULL", (family,))}
        copies, found = self.branches(family), {}   # a branch repeats the receipts, at the same time
        own = {(row[0], row[1]) for row in self.db.execute("SELECT memory, at FROM support WHERE family=?", (family,))}
        for row in self.db.execute("SELECT * FROM support WHERE memory IN (SELECT memory FROM support WHERE family=? "
                                   "UNION SELECT memory FROM evidence v JOIN members m ON m.entry=v.entry "
                                   "JOIN conversations c ON c.id=m.chat WHERE c.family=?)", (family, family)):
            item = found.setdefault(row["memory"], {"relations": set(), "elsewhere": False})
            if row["family"] == family or row["entry"] in anchors or (row["native"] and row["native"] in natives):
                item["relations"].add(row["relation"])
            elif row["session"] in copies and row["at"] and (row["memory"], row["at"]) in own:
                continue
            elif row["relation"] in {"supports", "saved"}:
                item["elsewhere"] = True
        return found

    @staticmethod
    def _passages_of(db: sqlite3.Connection, family: str) -> set[str]:
        return {row[0] for row in db.execute("SELECT DISTINCT m.entry FROM members m JOIN conversations c "
                                             "ON c.id=m.chat WHERE c.family=?", (family,))}

    def shared_with(self, family: str) -> int:
        """How many other chats hold passages of this one (branches made from it, or that it was made from)."""

        return int(self.db.execute(
            "SELECT count(DISTINCT o.family) FROM members m JOIN conversations c ON c.id=m.chat "
            "JOIN members n ON n.entry=m.entry JOIN conversations o ON o.id=n.chat "
            "WHERE c.family=? AND o.family<>?", (family, family)).fetchone()[0])

    def _drop_family(self, db: sqlite3.Connection, family: str, *, block: bool) -> bool:
        """Remove a chat's text everywhere it is kept. ``block``: for good, so no later read or copy restores it."""

        if not block:
            self._hand_over(db, family)
        anchors = self._passages_of(db, family)
        if block:
            db.execute("INSERT OR IGNORE INTO exclusions VALUES(?)", (family,))
            if not self._asked(db, family):
                db.execute("INSERT OR IGNORE INTO removed SELECT DISTINCT m.native FROM members m JOIN conversations c "
                           "ON c.id=m.chat WHERE c.family=? AND m.native IS NOT NULL", (family,))
            db.execute("INSERT OR IGNORE INTO claims(memory) SELECT memory FROM support WHERE family=?", (family,))
            db.execute("UPDATE claims SET source_deleted=1 WHERE memory IN (SELECT memory FROM support WHERE family=?)",
                       (family,))
            db.execute("DELETE FROM support WHERE family=?", (family,))
            db.execute("UPDATE logs SET state='blocked', chat=NULL WHERE family=?", (family,))
        for anchor in anchors:
            if block:
                db.execute("UPDATE claims SET source_deleted=1 WHERE memory IN "
                           "(SELECT memory FROM evidence WHERE entry=?)", (anchor,))
                db.execute("DELETE FROM support WHERE entry=?", (anchor,))
            db.execute("DELETE FROM entries WHERE id=?", (anchor,))
        return bool(db.execute("DELETE FROM conversations WHERE family=?", (family,)).rowcount or anchors)

    @staticmethod
    def _hand_over(db: sqlite3.Connection, family: str) -> None:
        """Before an old chat's text goes: what a newer branch still holds of it becomes that branch's own."""

        for row in db.execute(
                "SELECT m.entry, n.chat, n.position FROM members m JOIN conversations c ON c.id=m.chat "
                "JOIN members n ON n.entry=m.entry JOIN conversations o ON o.id=n.chat "
                "WHERE c.family=? AND o.family<>? GROUP BY m.entry", (family, family)).fetchall():
            db.execute("UPDATE OR IGNORE entries SET chat=?, position=?, point=? WHERE id=?",
                       (row["chat"], row["position"], point_at(row["position"]), row["entry"]))
            db.execute("DELETE FROM members WHERE entry=? AND chat IN (SELECT id FROM conversations WHERE family=?)",
                       (row["entry"], family))

    def drop(self, family: str, *, natives: Iterable[str] = ()) -> None:
        """Delete a chat and keep it from ever coming back. What was learned from it is the caller's to settle.

        ``natives``: messages its log holds that were not stored yet, so that a branch does not bring them in.
        """

        with self._write() as db:
            db.execute("DELETE FROM asked WHERE family=?", (family,))
            self._drop_family(db, family, block=True)
            ids = [(_id(native)[:32],) for native in natives]
            db.executemany("INSERT OR IGNORE INTO removed VALUES(?)", ids)
            db.executemany(_DELETE_NATIVE, ids)
            db.execute("INSERT OR IGNORE INTO forgotten SELECT session FROM deletions WHERE family=? AND knowledge=1",
                       (family,))
            db.execute("DELETE FROM deletions WHERE family=?", (family,))
        self._reclaim()

    @staticmethod
    def _asked(db: sqlite3.Connection, family: str) -> bool:
        return db.execute("SELECT 1 FROM asked WHERE family=?", (family,)).fetchone() is not None

    @staticmethod
    def _withhold(db: sqlite3.Connection, family: str, reading: Reading) -> None:
        """The messages of a chat that asked not to be recorded, in whichever chat a branch copied them to. Apart
        from ``removed``, so that ``include`` never brings back what the user deleted."""

        ids = [_id(native)[:32] for native in reading.natives]
        db.execute("INSERT OR IGNORE INTO asked VALUES(?,?,0)", (family, reading.session))
        db.executemany("INSERT OR IGNORE INTO withheld VALUES(?,?)", [(native, family) for native in ids])
        db.executemany(_DELETE_NATIVE, [(native,) for native in ids])

    def begin_deletion(self, family: str, agent: str, session: str, *, with_knowledge: bool) -> None:
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO exclusions VALUES(?)", (family,))
            db.execute("INSERT OR REPLACE INTO deletions VALUES(?,?,?,?)", (family, agent, session, int(with_knowledge)))

    def deletions(self) -> list[sqlite3.Row]:
        """The deletions begun and not carried through."""

        return self.db.execute("SELECT * FROM deletions").fetchall()

    def note_erased(self, memories: Iterable[str], at: str, family: str, *, instead_of: Iterable[str] = ()) -> None:
        """``instead_of``: noted by an interrupted try at this deletion, and since then found worth keeping."""

        with self._write() as db:
            db.executemany("DELETE FROM erased WHERE memory=? AND family=?", [(memory, family) for memory in instead_of])
            db.executemany("INSERT OR REPLACE INTO erased VALUES(?,?,0,?)", [(memory, at, family) for memory in memories])

    def unsettled(self) -> list[sqlite3.Row]:
        """The chats that asked not to be recorded, and whose learned memories were not taken back yet."""

        return self.db.execute("SELECT * FROM asked WHERE settled=0").fetchall()

    def settled(self, family: str) -> None:
        with self._write() as db:
            db.execute("UPDATE asked SET settled=1 WHERE family=?", (family,))

    def note_vouched(self, rows: Iterable[tuple[str, str, str, str]], upto: int) -> None:
        """What vouches for a memory, as (memory, chat, when it was said, how): the journal forgets it after 90 days, and
        a deletion must still know. How: "taught" (learned from the chat), "made" or "saved" (on purpose, in the chat:
        new, or known already), "named" (the chat only bore on it); and with no chat, "confirmed" by the user, or "again"
        (saved on purpose when it was known already, as the journal has it). Kept also of chats that are deleted, whose
        word no longer counts: a memory's date must stay explained."""

        with self._write() as db:
            db.executemany("INSERT OR IGNORE INTO vouched VALUES(?,?,?,?)", rows)
            db.execute("INSERT OR REPLACE INTO notes VALUES('vouched',?)", (str(upto),))

    @staticmethod
    def _note_saved(db: sqlite3.Connection, reading: Reading) -> None:
        db.executemany("INSERT OR IGNORE INTO vouched VALUES(?,?,?,?)",
                       [(memory, reading.session, at, how) for memory, at, how in reading.saved])

    def note_saved(self, reading: Reading) -> None:
        with self._write() as db:
            self._note_saved(db, reading)

    def vouched(self, memories: Iterable[str]) -> Iterator[tuple[str, str, str, str]]:
        for memory in memories:
            yield from (tuple(row) for row in self.db.execute("SELECT * FROM vouched WHERE memory=?", (memory,)))

    def vouched_in(self, session: str) -> set[tuple[str, str]]:
        """The memories a chat taught or an agent saved in it, and how."""

        return {tuple(row) for row in self.db.execute(
            "SELECT DISTINCT memory, how FROM vouched WHERE session=? AND how IN ('taught','made','saved')", (session,))}

    def asked(self) -> set[str]:
        """Sessions the user asked not to record."""

        return {row[0] for row in self.db.execute("SELECT session FROM asked")}

    def forgotten(self) -> set[str]:
        """Sessions deleted together with what they taught, so their word no longer counts."""

        return {row[0] for row in self.db.execute("SELECT session FROM forgotten")}

    def is_deleted(self, session: str) -> bool:
        return self.db.execute("SELECT 1 FROM logs WHERE session=? AND family IN (SELECT family FROM exclusions) "
                               "AND family NOT IN (SELECT family FROM asked)", (session,)).fetchone() is not None

    def include(self, session: str) -> None:
        """Keep a chat again that asked not to be recorded, from its log's start; never one the user deleted."""

        with self._write() as db:
            for row in db.execute("SELECT family FROM asked WHERE session=?", (session,)).fetchall():
                db.execute("DELETE FROM exclusions WHERE family=?", (row["family"],))
                db.execute("DELETE FROM logs WHERE family=?", (row["family"],))
                db.execute("DELETE FROM asked WHERE family=?", (row["family"],))
                # Its messages may be held back by a branch of it as well, which copied the same words.
                db.execute("DELETE FROM withheld WHERE native IN (SELECT native FROM withheld WHERE family=?)",
                           (row["family"],))

    def in_project(self, anchor: str, project: str | None) -> bool:
        """Whether any chat that holds the passage worked in the project: a branch may be in another one."""

        return self.db.execute("SELECT 1 FROM members m JOIN chat_projects p ON p.chat=m.chat WHERE m.entry=? AND "
                               "p.project=?", (anchor, project)).fetchone() is not None

    def branches(self, family: str) -> set[str]:
        """The sessions of other chats that hold messages of this one: a copy, not a second source."""

        return {row[0] for row in self.db.execute(
            "SELECT DISTINCT h.session FROM members m JOIN conversations c ON c.id=m.chat "
            "JOIN members n ON n.entry=m.entry JOIN chats h ON h.chat=n.chat JOIN conversations o ON o.id=n.chat "
            "WHERE c.family=? AND o.family<>?", (family, family))}

    def empty_log(self) -> None:
        """Freed words leave the write-ahead log too, unless another process is reading (then at its next use)."""

        try:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        except sqlite3.OperationalError:
            pass

    def delete(self, source: Source, *, with_knowledge: bool) -> list[str]:
        """The base's contract: delete, and name the memories only this chat supported."""

        linked = self.linked_memories(source.family)
        self.drop(source.family)
        return sorted(memory for memory, item in linked.items() if with_knowledge
                      and "supports" in item["relations"] and not item["elsewhere"])

    def bytes_used(self) -> int:
        pages, free, size = (int(self.db.execute(f"PRAGMA {name}").fetchone()[0])
                             for name in ("page_count", "freelist_count", "page_size"))
        return (pages - free) * size

    def tidy(self, *, keep_days: int, max_bytes: int, now: datetime | None = None, deadline: float | None = None) -> int:
        """Remove chats quiet for longer than the limit, then, over the size limit, the longest quiet. Their
        links' quotes stay. Returns how many chats went. After ``deadline`` (monotonic) the next pass goes on."""

        late = lambda: deadline is not None and time.monotonic() >= deadline  # noqa: E731

        cutoff = _utc((now or datetime.now(timezone.utc)) - timedelta(days=keep_days))
        removed = 0
        for row in self.db.execute("SELECT c.family, max(h.last_at) AS last_at FROM chats h JOIN conversations c "
                                   "ON c.id=h.chat GROUP BY c.family").fetchall():
            if late():
                break
            if row["last_at"] and _before(row["last_at"], cutoff):
                self._expire(row["family"])
                removed += 1
        used = self.bytes_used()
        if used > max_bytes and not late():
            # By each chat's share of the text: the search index gives its room back only once it is tidied below.
            chats = self.db.execute(
                "SELECT c.family, (SELECT max(h.last_at) FROM chats h JOIN conversations b ON b.id=h.chat "
                " WHERE b.family=c.family) AS last_at, sum(length(e.body)+400) AS share FROM entries e "
                "JOIN conversations c ON c.id=e.chat GROUP BY c.family ORDER BY last_at").fetchall()
            total = sum(row["share"] for row in chats) or 1
            excess = total * (1 - max_bytes * _ROOM / used)
            for row in chats:
                if excess <= 0 or late():
                    break
                self._expire(row["family"])
                excess -= row["share"]
                removed += 1
                # Chats this old no longer fit, so an import does not bring them back only to remove them again.
                self.note("floor", max(self.noted("floor") or "", row["last_at"] or ""))
            with self.db:
                self.db.execute("INSERT INTO words(words) VALUES ('optimize')")
        if removed:
            self._reclaim()
        return removed

    def _expire(self, family: str) -> None:
        with self._write() as db:
            self._drop_family(db, family, block=False)
            db.execute("UPDATE logs SET state='expired', chat=NULL WHERE family=?", (family,))

    def noted(self, name: str) -> str | None:
        row = self.db.execute("SELECT value FROM notes WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def note(self, name: str, value: str) -> None:
        with self.db as db:
            db.execute("INSERT OR REPLACE INTO notes VALUES(?,?)", (name, value))

    def summary(self) -> dict[str, Any]:
        one = lambda sql: self.db.execute(sql).fetchone()  # noqa: E731
        spans = one("SELECT count(DISTINCT c.family), min(h.first_at), max(h.last_at) FROM chats h "
                    "JOIN conversations c ON c.id=h.chat")
        return {
            "chats": int(spans[0]), "passages": int(one("SELECT count(*) FROM entries")[0]), "from": spans[1],
            "to": spans[2], "bytes": self.bytes_used(),
            "blocked": int(one("SELECT count(*) FROM exclusions")[0]),
            "linked": int(one("SELECT count(DISTINCT memory) FROM support")[0]),
            "waiting": int(self.noted("waiting") or 0), "last_run": self.noted("last_run"),
        }


def _screened(entry: Any) -> str | None:
    try:
        return _screen(entry)
    except ValueError:   # a time or memory id no version we know writes
        return None


def _before(value: str, cutoff: str) -> bool:
    left, right = moment(value), moment(cutoff)
    return left is not None and right is not None and left < right


def _excerpt(body: str, terms: Sequence[str], *, characters: int = 300) -> str:
    lowered = body.casefold()
    places = [place for term in terms if (place := lowered.find(term)) >= 0]
    start = max(0, (min(places) if places else 0) - 90)
    text = " ".join(body[start:start + characters].split())
    return ("…" if start else "") + text + ("…" if start + characters < len(body) else "")
