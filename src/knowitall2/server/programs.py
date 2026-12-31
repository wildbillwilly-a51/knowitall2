"""Other programs' connections to the server: a key that can only do what its owner chose.

An agent's key (``accounts``) reads and changes the whole memory and may
download it, which is right for a coding agent's computer and far too much
for a web app. A program, such as a console that repairs computers, gets
its own kind of key, kept in its own table, so no agent's route accepts it.
It has only the rights the owner ticked, each of which can be taken back:

- ``shared``: search the memories shared with this program or with all programs.
- ``add``: add a lesson. It is saved as the program's own and as inferred,
  never as the user's words. Shared search finds it only for the submitting
  program, unless private. Agents and ``everything`` can find both kinds.
- ``everything``: search every active memory.

Sharing belongs to the exact words that were shared. A memory that replaces
a shared one, or whose words change, is not shared until the owner says so,
so nothing private becomes visible because KnowItAll2 tidied up. And when the
server's memory is put back from a backup, no program may do anything until the
owner has looked: what was removed or stopped since then would be back.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets as token_source
import sqlite3
import uuid
from typing import Any, Iterable

from ..memory import (
    DISPUTED_TAG, PARTIAL_MATCH_SHARE, PROVISIONAL_TAG, STRONG_MATCH_SHARE, Memory, MemoryInputError, _covers,
    _fts_match, _query_terms, _row_tokens, _tokens,
)
from ..store import RecordRow, Store
from . import accounts, later
from .accounts import AccountError

KEY_PREFIX = "kip_"
RIGHTS = ("shared", "add", "everything")
MAX_FOUND = 10
MAX_QUERY = 400
# A program that keeps repeating itself must not fill the memory.
ADDED_PER_DAY = 50


def rights_from(value: object) -> list[str]:
    """The rights in a request, in a fixed order; anything unknown is refused rather than left out."""

    chosen = value if isinstance(value, list) else []
    if any(right not in RIGHTS for right in chosen):
        raise AccountError("that is not something a program can be allowed to do")
    return [right for right in RIGHTS if right in chosen]


# --- Connecting ---


def new_code(store: Store, name: object, rights: object, *, now: str) -> dict[str, Any]:
    """A one-time code for one program; the only time the code itself is seen."""

    label, allowed = accounts._clean(name, 80), rights_from(rights)
    if label is None:
        raise AccountError("give the program a name, such as \"Console\"")
    if not allowed:
        raise AccountError("choose at least one thing the program may do")
    raw = "".join(token_source.choice(accounts.CODE_ALPHABET) for _ in range(16))
    entry = {"id": "pj-" + uuid.uuid4().hex[:10], "name": label, "rights": allowed, "created_at": now,
             "expires_at": later(now, seconds=accounts.JOIN_CODE_MINUTES * 60)}
    store.connection.execute(
        "INSERT INTO server_program_codes (id, code_hash, name, rights, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
        (entry["id"], accounts._hash(raw), label, json.dumps(allowed), now, entry["expires_at"]),
    )
    return {**entry, "code": "-".join(raw[index:index + 4] for index in range(0, 16, 4))}


def waiting_codes(store: Store, *, now: str) -> list[dict[str, Any]]:
    rows = store.connection.execute(
        "SELECT id, name, rights, created_at, expires_at FROM server_program_codes "
        "WHERE used_at IS NULL AND cancelled_at IS NULL AND expires_at > ? ORDER BY created_at", (now,)).fetchall()
    return [{**dict(row), "rights": json.loads(row["rights"])} for row in rows]


def cancel_code(store: Store, code_id: str, *, now: str) -> bool:
    return store.connection.execute(
        "UPDATE server_program_codes SET cancelled_at = ? WHERE id = ? AND used_at IS NULL AND cancelled_at IS NULL",
        (now, code_id)).rowcount == 1


def redeem(store: Store, code: object, *, now: str) -> tuple[str, dict[str, Any]]:
    """Spend a program's code: its connection and its key, which is returned only this once."""

    code_hash = accounts._hash(accounts._normalize_code(code if isinstance(code, str) else ""))
    with store.transaction():
        row = store.connection.execute(
            "SELECT id, name, rights FROM server_program_codes WHERE code_hash = ? AND used_at IS NULL "
            "AND cancelled_at IS NULL AND expires_at > ?", (code_hash, now)).fetchone()
        if row is None:
            raise AccountError(
                "this code does not work: it may be mistyped, used already, cancelled, or expired "
                f"(a code lasts {accounts.JOIN_CODE_MINUTES} minutes). Make a new one on the server's page, under "
                "Other programs")
        key, program_id = KEY_PREFIX + token_source.token_urlsafe(32), "p-" + uuid.uuid4().hex[:10]
        store.connection.execute(
            "INSERT INTO server_programs (id, name, rights, key_hash, created_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?)",
            (program_id, row["name"], row["rights"], accounts._hash(key), now, now))
        store.connection.execute("UPDATE server_program_codes SET used_at = ?, program_id = ? WHERE id = ?",
                                 (now, program_id, row["id"]))
    return key, {"id": program_id, "name": row["name"], "rights": json.loads(row["rights"])}


def authenticate(store: Store, key: str, *, now: str) -> dict[str, Any] | None:
    """The program a key belongs to with the rights it has now, or None."""

    if not key.startswith(KEY_PREFIX):
        return None
    offered = accounts._hash(key)
    row = store.connection.execute(
        "SELECT id, name, rights, key_hash, last_seen_at FROM server_programs "
        "WHERE key_hash = ? AND removed_at IS NULL", (offered,)).fetchone()
    if row is None or not hmac.compare_digest(row["key_hash"], offered):
        return None
    if row["last_seen_at"] is None or later(row["last_seen_at"], seconds=accounts.CHECK_IN_SECONDS) <= now:
        store.connection.execute("UPDATE server_programs SET last_seen_at = ? WHERE id = ?", (now, row["id"]))
    return {"id": row["id"], "name": row["name"], "rights": json.loads(row["rights"])}


def programs(store: Store) -> list[dict[str, Any]]:
    rows = store.connection.execute(
        "SELECT id, name, rights, created_at, last_seen_at FROM server_programs WHERE removed_at IS NULL "
        "ORDER BY created_at DESC").fetchall()
    return [{**dict(row), "rights": json.loads(row["rights"])} for row in rows]


def set_rights(store: Store, program_id: str, rights: object) -> bool:
    """Give or take back rights; the key stays. With none left it can do nothing until one is given again."""

    return store.connection.execute("UPDATE server_programs SET rights = ? WHERE id = ? AND removed_at IS NULL",
                                    (json.dumps(rights_from(rights)), program_id)).rowcount == 1


def remove(store: Store, program_id: str, *, now: str) -> bool:
    """Stop a program's key working, at once. What it added stays."""

    with store.transaction():
        store.connection.execute("DELETE FROM server_shared_to WHERE program_id = ?", (program_id,))
        return store.connection.execute("UPDATE server_programs SET removed_at = ? WHERE id = ? AND removed_at IS NULL",
                                        (now, program_id)).rowcount == 1


def pause_all(connection: sqlite3.Connection, *, now: str) -> None:
    """Take back every right and code, in a backup and in a memory that was put back from one. The keys stay."""

    connection.execute("UPDATE server_programs SET rights = '[]' WHERE removed_at IS NULL")
    connection.execute("UPDATE server_program_codes SET cancelled_at = ? WHERE used_at IS NULL AND cancelled_at IS NULL",
                       (now,))


# --- Sharing ---


def _words(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def share(store: Store, record_id: str, *, text: object, by: str, now: str, audience: object = "all",
          legacy: bool = False) -> RecordRow:
    """Let programs find one memory with exactly these words, which are the ones that were read before."""

    with store.transaction():
        row = store.get(record_id.strip().strip("[]"))
        if row is None or row.status != "active":
            raise AccountError("there is no such memory in use any more")
        if row.text != text:
            raise AccountError("its words changed meanwhile, so it was not shared. Look for it again and read it first")
        if legacy and store.connection.execute(
                "SELECT 1 FROM server_shared_to WHERE record_id = ?", (row.id,)).fetchone():
            raise AccountError("reload the page to choose which programs can find this memory")
        values = (row.id, _words(row.text), now, by[:80])
        if audience != "all":
            if not isinstance(audience, list) or not audience or not all(isinstance(p, str) for p in audience):
                raise AccountError("choose at least one program or all programs")
            selected = set(audience)
            if not selected.issubset(p["id"] for p in programs(store)):
                raise AccountError("a selected program is no longer connected")
        end_sharing(store, row.id)
        if audience == "all":
            store.connection.execute(
                "INSERT INTO server_shared (record_id, text_hash, shared_at, shared_by) VALUES (?, ?, ?, ?)", values)
        else:
            store.connection.executemany(
                "INSERT INTO server_shared_to (program_id, record_id, text_hash, shared_at, shared_by) "
                "VALUES (?, ?, ?, ?, ?)", ((p, *values) for p in selected))
        # What it came in the place of has nothing left to share.
        for mark in store.connection.execute(
                "SELECT record_id FROM server_shared UNION SELECT record_id FROM server_shared_to").fetchall():
            if mark["record_id"] == row.id:
                continue
            old = store.get(mark["record_id"])
            if old is not None and old.status == "superseded" and (now_is := Memory(store)._standing(old)) and now_is.id == row.id:
                end_sharing(store, old.id)
    return row


def end_sharing(store: Store, record_id: str) -> bool:
    """Programs no longer find it. Agents still do, and an answer already given cannot be taken back."""

    with store.transaction():
        everyone = store.connection.execute("DELETE FROM server_shared WHERE record_id = ?", (record_id,)).rowcount
        selected = store.connection.execute("DELETE FROM server_shared_to WHERE record_id = ?", (record_id,)).rowcount
        return bool(everyone or selected)


def _is_shared(row: RecordRow | None, text_hash: str) -> bool:
    return row is not None and row.status == "active" and _words(row.text) == text_hash


# Both search and duplicate receipts must respect the authenticated program's audience.
_VISIBLE = """SELECT record_id, text_hash FROM server_shared
              UNION ALL SELECT record_id, text_hash FROM server_shared_to WHERE program_id = ?"""


def _shared_rows(store: Store, program_id: str | None) -> list[RecordRow]:
    marks = store.connection.execute(_VISIBLE, (program_id,)).fetchall()
    return [row for mark in marks if _is_shared(row := store.get(mark["record_id"]), mark["text_hash"])]


def shared(store: Store) -> list[dict[str, Any]]:
    """What the owner sees: every shared memory, and for one that is no longer in use what came in its place."""

    marks = store.connection.execute(
        "SELECT record_id, text_hash, shared_at, shared_by, NULL AS recipients FROM server_shared "
        "UNION ALL SELECT record_id, text_hash, shared_at, shared_by, group_concat(program_id) "
        "FROM server_shared_to GROUP BY record_id ORDER BY shared_at DESC, record_id").fetchall()
    held = {mark["record_id"] for mark in marks}
    listed = []
    for mark in marks:
        row = store.get(mark["record_id"])
        entry = {"id": mark["record_id"], "text": row.text if row else "", "shared_at": mark["shared_at"],
                 "shared_by": mark["shared_by"], "found": _is_shared(row, mark["text_hash"]),
                 "audience": sorted(mark["recipients"].split(",")) if mark["recipients"] else "all"}
        if not entry["found"]:
            now_is = Memory(store)._standing(row) if row and row.status == "superseded" else row
            if now_is is not None and now_is.status == "active" and (now_is.id == mark["record_id"] or now_is.id not in held):
                entry["now"] = {"id": now_is.id, "text": now_is.text}
        listed.append(entry)
    return listed


# --- Searching ---


def _described(row: RecordRow, *, everything: bool) -> dict[str, Any]:
    tags = {tag.casefold() for tag in row.tags}
    found = {"id": row.id, "kind": row.kind, "text": row.text, "verification": row.verification,
             "saved_at": row.created_at, "confirmed_at": row.confirmed_at,
             "doubtful": bool(tags & {PROVISIONAL_TAG, DISPUTED_TAG})}
    # Which project it is from, and who saved it, belong to the private part of the memory.
    return {**found, "project": row.project_name, "agent": row.source_agent} if everything else found


def _ranked(rows: Iterable[tuple[RecordRow, list[str]]], weights: dict[Any, float], limit: int) -> list[RecordRow]:
    total, scored = sum(weights.values()) or 1.0, []
    for place, (row, tokens) in enumerate(rows):
        covered = [term for term in weights if _covers(tokens, term)]
        share_of = sum(weights[term] for term in covered) / total
        if share_of >= STRONG_MATCH_SHARE or (share_of >= PARTIAL_MATCH_SHARE and (len(covered) > 1 or len(weights) < 3)):
            scored.append((-share_of, place, row))
    return [row for _, _, row in sorted(scored, key=lambda item: item[:2])[:limit]]


def search(store: Store, query: object, *, everything: bool, limit: object = 5,
           program_id: str | None = None) -> list[dict[str, Any]]:
    """The memories that fit, best first. Without ``everything`` it looks at the shared ones only, and at nothing
    else in any way: not for the ranking, nor in the answer when there is none."""

    words = " ".join(query.split())[:MAX_QUERY] if isinstance(query, str) else ""
    terms = _query_terms(words)
    match = _fts_match(terms)
    if match is None:
        raise MemoryInputError("search for one or more words that mean something, such as a program or an error")
    count = min(max(limit, 1), MAX_FOUND) if isinstance(limit, int) and not isinstance(limit, bool) else 5
    if everything:
        weights, _ = Memory(store)._term_weights(terms, project_id=None, scope="everywhere")
        rows = [(row, _row_tokens(row)) for row, _ in
                store.search(match, project_id=None, scope="everywhere", limit=max(60, count * 6))]
    else:
        # The words only: labels can come from private memories that were joined to it.
        rows = [(row, _tokens(row.text)) for row in _shared_rows(store, program_id)]
        weights = {term: math.log(1 + max(1, len(rows)) / (sum(_covers(tokens, term) for _, tokens in rows) or 0.5))
                   for term in terms}
    return [_described(row, everything=everything) for row in _ranked(rows, weights, count)]


def add_lesson(store: Store, program: dict[str, Any], text: object, *, private: bool = False, now: str,
               ) -> dict[str, Any]:
    """Save what a program learned. Only its own shared search sees a new, non-private lesson.

    Sent again after a lost answer, it is the same lesson.
    """

    with store.transaction():
        recent = store.connection.execute(
            "SELECT COUNT(*) FROM server_program_lessons WHERE program_id = ? AND added_at > ?",
            (program["id"], later(now, seconds=-86400))).fetchone()[0]
        result = Memory(store, agent=program["name"], clock=lambda: now).remember(
            text, kind="lesson", scope="global", source="inferred", detect_project=False, touch_existing=False)
        if result.status == "already_known":
            # Only its own: that a private memory says the same must not make that one visible.
            mark = store.connection.execute(f"SELECT text_hash FROM ({_VISIBLE}) WHERE record_id = ?",
                                            (program["id"], result.record.id)).fetchone()
            seen = mark is not None and _is_shared(result.record, mark["text_hash"])
            return {"result": "known", "id": result.record.id if seen else None}
        if recent >= ADDED_PER_DAY:
            raise AccountError(f"a program can add at most {ADDED_PER_DAY} lessons a day")
        store.connection.execute("INSERT INTO server_program_lessons (record_id, program_id, added_at) VALUES (?, ?, ?)",
                                 (result.record.id, program["id"], now))
        if not private:
            share(store, result.record.id, text=result.record.text, by=program["name"], now=now,
                  audience=[program["id"]])
    return {"result": "added", "id": result.record.id}
