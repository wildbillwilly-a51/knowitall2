"""Sharing memories through a KnowItAll2 server, as whole rows of the shared tables.

Both sides speak in changes: one row of one shared table
(``store.SYNCED_TABLES``) written or deleted. Triggers in the database note
every change (``store.TRACK_KEY``), so the code that saves memories does not
need to know whether a server exists.

- A server numbers every change it accepts. A computer asks for the changes
  since the last number it saw, and gets each changed row once, as it is now.
- A computer sends its own changes as operations, each with an id made on
  the computer, so sending one twice changes nothing.

This module holds what both sides share; the server's side is in ``server``.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime
from typing import Any, Iterable, Sequence

from . import journal
from .question_schema import check_question
from .secrets import contains_secret
from .store import APPLYING_KEY, SYNCED_TABLES, TRACK_KEY, Store, SyncedTable, scrub

MAX_TEXT = 20_000
CURSOR_KEY = "sync.cursor"
# The schema this computer last fetched under, and the columns the server last said it shares (mixed versions).
FETCHED_SCHEMA_KEY = "sync.fetched_schema"
SERVER_COLUMNS_KEY = "sync.server_columns"
# Columns added to a table after its first version, and the value a row has before anything fills them. A row is
# sent without them while they hold it: a computer that has not fetched them yet (one that pulled them with an
# older version, which had nowhere to keep them) must not send the empty value over the server's filled one.
UNSET_LATE_COLUMNS: dict[str, dict[str, Any]] = {"systems": {"asset": "", "asset_from": None}}
SOURCE_KEY = "sync.source"
# Written only by the server that polls the linked sources (docs/source-identity-design.md): a computer never sends
# them, and never sends what those sources report when it sends its whole memory again.
SERVER_WRITTEN_TABLES = ("source_links", "source_bindings", "identifiers", "relations")
EPOCH_KEY = "sync.server_epoch"

# The wire contract follows the fields' readers, not SQLite's permissive types.
# It applies to both directions; omitted columns still support older peers.
_NULLABLE = {
    "projects": {"remote"},
    "systems": {"profiled", "asset_from"},
    "records": {"project_id", "source_agent", "source_session", "confirmed_at", "superseded_by",
                "retired_reason", "last_used_at", "source_computer"},
    "record_notes": {"system_id"},
    "observations": {"system_id", "seen_at", "gone_at"},
    "questions": {"answered_at", "answer"},
    "question_stages": {"plain", "reason"},
    "agent_tasks": {"question_id", "system_id", "project_id", "facet", "result"},
    "source_links": {"complete_at", "error"},
    "source_bindings": {"system_id", "decision", "inactive_at"},
    "identifiers": {"suspended_at", "gone_at"},
    "relations": {"ended_at"},
    "assertions": {"withdrawn_at"},
    "memory_links": {"removed_at"},
}
_INTEGERS = {("records", "recall_count"), ("agent_tasks", "offered"), ("reviews", "failures"),
             ("source_links", "interval_minutes"), ("source_links", "poll"), ("source_bindings", "generation")}


def _check_json(table: str, column: str, value: str) -> None:
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        raise SyncError(f"{table}.{column} must hold JSON text") from None
    if (table, column) == ("question_stages", "labels"):
        valid = isinstance(decoded, dict) and all(isinstance(label, str) for label in decoded.values())
    elif (table, column) == ("questions", "options"):
        valid = isinstance(decoded, list) and all(
            isinstance(option, dict) and isinstance(option.get("key"), str)
            and isinstance(option.get("label"), str) for option in decoded
        )
    else:
        valid = isinstance(decoded, list) and all(isinstance(item, str) for item in decoded)
    if not valid:
        raise SyncError(f"{table}.{column} has the wrong JSON structure")


class SyncError(ValueError):
    """A change that cannot be applied, with a reason the sender can show."""


def set_tracking(store: Store, on: bool = True) -> None:
    """Start or stop noting changes to the shared tables in this database."""

    with store.transaction():
        if on:
            store.set_meta(TRACK_KEY, "1")
        else:
            store.connection.execute("DELETE FROM meta WHERE key = ?", (TRACK_KEY,))


def table_for(name: object) -> SyncedTable:
    table = SYNCED_TABLES.get(name) if isinstance(name, str) else None
    if table is None:
        raise SyncError(f"unknown table: {name!r}")
    return table


def read_row(connection: sqlite3.Connection, table: SyncedTable, key: str) -> dict[str, Any] | None:
    row = connection.execute(
        f"SELECT {', '.join(table.columns)} FROM {table.name} WHERE {table.key} = ?", (key,),
    ).fetchone()
    return dict(zip(table.columns, row)) if row is not None else None


def write_row(connection: sqlite3.Connection, table: SyncedTable, row: dict[str, Any]) -> None:
    """Insert a row, or update the columns it carries; columns it leaves out keep their value."""

    # SQLite checks INSERT's required fields before reaching ON CONFLICT.
    # Merge first so valid partial updates work even for required columns.
    row = {**(read_row(connection, table, row[table.key]) or {}), **row}
    if table.name == "questions":
        _check_question_row(row)
    columns = list(row)
    updates = [column for column in columns if column != table.key]
    conflict = (
        "DO UPDATE SET " + ", ".join(f"{column} = excluded.{column}" for column in updates) if updates else "DO NOTHING"
    )
    connection.execute(
        f"INSERT INTO {table.name} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))}) "
        f"ON CONFLICT ({table.key}) {conflict}",
        tuple(row[column] for column in columns),
    )


def delete_row(connection: sqlite3.Connection, table: SyncedTable, key: str) -> None:
    connection.execute(f"DELETE FROM {table.name} WHERE {table.key} = ?", (key,))


def check_key(key: object) -> str:
    if not isinstance(key, str) or not key or len(key) > 200:
        raise SyncError("each change needs a key of at most 200 characters")
    return key


def check_row(table: SyncedTable, key: str, row: object, *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """A cleaned copy of a row sent for ``table``, or :class:`SyncError` saying what is wrong."""

    if not isinstance(row, dict):
        raise SyncError("a written row must be an object")
    unknown = sorted(set(row) - set(table.columns))
    if unknown:
        raise SyncError(f"{table.name} has no column {', '.join(unknown)}")
    if row.get(table.key, key) != key:
        raise SyncError(f"the row's {table.key} does not match the change's key")
    cleaned = {table.key: key}
    for column, value in row.items():
        field = f"{table.name}.{column}"
        if value is None:
            if column not in _NULLABLE.get(table.name, set()):
                raise SyncError(f"{field} may not be empty")
            cleaned[column] = None
            continue
        if (table.name, column) in _INTEGERS:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise SyncError(f"{field} must be a nonnegative whole number")
        elif not isinstance(value, str):
            raise SyncError(f"{field} must be text")
        if isinstance(value, str) and len(value) > MAX_TEXT:
            raise SyncError(f"{field} is longer than {MAX_TEXT} characters")
        if column in table.json_columns:
            _check_json(table.name, column, value)
        if column.endswith("_at"):
            try:
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
                    raise ValueError("noncanonical time")
                datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                raise SyncError(f"{field} must be a UTC time in YYYY-MM-DDTHH:MM:SSZ form") from None
        cleaned[column] = value
    if table.name == "questions":
        _check_question_row({**(existing or {}), **cleaned})
    return cleaned


def screen_row(table: SyncedTable, row: dict[str, Any], existing: dict[str, Any] | None) -> dict[str, Any]:
    """Screen a checked row's new or changed free text for secrets, as the store screens what is written here.

    Memory content (``table.content``) holding one is refused; a secret in what was said about a memory
    (``table.prose``) is redacted. Text kept unchanged passes, so retiring a memory saved before the screening
    knew a shape is never refused (review 2026-10-24, R4). JSON columns are read string by string.
    """

    content = []
    for column in table.content:
        if not isinstance(row.get(column), str) or (existing is not None and row[column] == existing.get(column)):
            continue
        if column in table.json_columns:
            # Element by element: a list that keeps an old tag while losing another (closing a question takes off
            # "disputed") is a cleanup, and the tag it keeps was there before.
            before = _decoded_list(existing.get(column)) if existing is not None else []
            content.extend(item for item in _decoded_list(row[column]) if item not in before)
        else:
            content.append(row[column])
    if contains_secret("\n".join(str(text) for text in content)):
        raise SyncError("the memory looks like it holds a secret; save where the secret is kept instead")
    redact_prose(table, row, existing)
    return row


def redact_prose(table: SyncedTable, row: dict[str, Any], existing: dict[str, Any] | None = None) -> bool:
    """Redact any secret in the row's prose columns that are new or changed against ``existing``; whether any was."""

    redacted = False
    for column in table.prose:
        value = row.get(column)
        if not isinstance(value, str) or (existing is not None and value == existing.get(column)):
            continue
        if column in table.json_columns:
            decoded = json.loads(value)
            cleaned = scrub(decoded)
            if cleaned != decoded:
                row[column], redacted = json.dumps(cleaned), True
        else:
            cleaned = scrub(value)
            if cleaned != value:
                row[column], redacted = cleaned, True
    return redacted


def _decoded_list(value: object) -> list[Any]:
    try:
        decoded = json.loads(value) if isinstance(value, str) else []
    except ValueError:
        return []
    return decoded if isinstance(decoded, list) else [decoded]


def _check_question_row(row: dict[str, Any]) -> None:
    if "kind" not in row:
        return  # a partial update is checked against the stored kind by write_row
    try:
        fields = {column: json.loads(row[column]) for column in ("record_ids", "options") if column in row}
        check_question(row["kind"], **fields)
    except ValueError as exc:
        raise SyncError(str(exc)) from None


def stamp(table: SyncedTable, row: dict[str, Any]) -> str | None:
    """When a version of a row was made, by the table's newest-wins columns."""

    for column in table.stamp:
        if row.get(column) is not None:
            return str(row[column])
    return None


def latest_change(store: Store) -> int:
    return int(store.connection.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0])


HISTORY_KEY = "sync.history"


def history(store: Store) -> dict[str, Any] | None:
    raw = store.get_meta(HISTORY_KEY)
    if raw is None:
        return None
    try:
        value = json.loads(raw)
        if not valid_history(value):
            raise ValueError("invalid history witness")
        return value
    except (ValueError, TypeError) as exc:
        raise SyncError("the local server-history witness needs repair; it has been preserved") from exc


def valid_history(value: object) -> bool:
    return (isinstance(value, dict) and isinstance(value.get("seq"), int)
            and not isinstance(value["seq"], bool) and 0 <= value["seq"] <= 2**62
            and isinstance(value.get("token"), str)
            and (value["token"] == "0" if value["seq"] == 0
                 else re.fullmatch(r"[0-9a-f]{32}", value["token"]) is not None))


def history_witness(store: Store) -> dict[str, Any] | None:
    """The server's newest change number and its token, which a computer keeps and sends back; None for a store
    without history tokens (only a server has them, ``server.ensure_history_tokens``)."""

    if "token" not in {row[1] for row in store.connection.execute("PRAGMA table_info(changes)")}:
        return None
    row = store.connection.execute("SELECT seq, token FROM changes ORDER BY seq DESC LIMIT 1").fetchone()
    if row is None:
        return {"seq": 0, "token": "0"}
    return {"seq": row[0], "token": row[1]} if row[1] is not None else None


def history_matches(store: Store, witness: object) -> bool:
    if witness is None:
        return True  # first connection or legacy request, with no previous claim
    if not valid_history(witness):
        return False
    if witness["seq"] == 0:
        return True
    row = store.connection.execute("SELECT token FROM changes WHERE seq = ?", (witness["seq"],)).fetchone()
    return row is not None and row[0] == witness["token"]


def keep_history(store: Store, witness: dict[str, Any] | None) -> None:
    """Keep the server's witness, with the cursor it covers (the cursor as it is now, in the same transaction that
    moves it), so progress an older version here makes without a witness is noticed (``history_uncovered``)."""

    if witness is None:  # legacy server
        return
    if not valid_history(witness):
        raise SyncError("the server returned an invalid history witness")
    previous = history(store)
    if previous and (witness["seq"] < previous["seq"] or
                     (witness["seq"] == previous["seq"] and witness["token"] != previous["token"])):
        raise SyncError("the server returned inconsistent history; nothing was acknowledged")
    kept = {"seq": witness["seq"], "token": witness["token"], "cursor": cursor(store)}
    store.set_meta(HISTORY_KEY, json.dumps(kept, sort_keys=True))


# How many of the server's versions of a row a computer keeps, newest first (``sync_seen.lineage``).
LINEAGE_LIMIT = 8
_TOKEN = re.compile(r"[0-9a-f]{32}")


def valid_lineage(value: object) -> bool:
    """Each entry [number, token], or [number, token, "delete"] for a version that deleted the row."""

    return (isinstance(value, list) and 0 < len(value) <= LINEAGE_LIMIT and all(
        isinstance(pair, list) and len(pair) in (2, 3) and isinstance(pair[0], int) and not isinstance(pair[0], bool)
        and pair[0] > 0 and isinstance(pair[1], str) and _TOKEN.fullmatch(pair[1])
        and (len(pair) == 2 or pair[2] == "delete") for pair in value))


def _lineage(raw: object) -> list[list[Any]]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return []
    return value if valid_lineage(value) else []


def note_seen(connection: sqlite3.Connection, name: str, key: str, seq: int, token: object, *,
              sent: bool = False, deleted: bool = False) -> None:
    """Keep the server's number of the version of a row this computer now holds, and its token, before the
    versions it was built on, newest first. ``sent``: the version is one sent from here and taken by the server,
    built on the versions it was sent with (in this history, or kept from the one before a restore). Otherwise it
    is the server's own (fetched, or kept over the one sent): it follows only what this computer saw of the row in
    this same history, never the versions of a copy that lost to it. ``deleted``: the
    version deleted the row, which a delete sent again after a restore passes over to the version it ended. A
    number lower than the one kept changes nothing."""

    found = connection.execute("SELECT seq, lineage FROM sync_seen WHERE tbl = ? AND key = ?", (name, key)).fetchone()
    if found is not None and (found[0] > seq or (found[0] == seq and _lineage(found[1]))):
        # Older, or the same version already noted with its versions (one sent from here, fetched back).
        return
    lineage = None
    if isinstance(token, str) and _TOKEN.fullmatch(token):
        if found is not None:
            earlier = _lineage(found[1])
            if earlier and earlier[0][0] != found[0]:
                earlier = []   # written by an older version here, which kept the number but not the versions
        else:
            earlier = []
        if deleted and not sent:
            # A delete fetched from the server ended a version this computer may never have seen (another
            # computer's later edit): it proves nothing about the versions seen before.
            earlier = []
        elif found is None:
            # Not seen in this history yet: a version sent again after a restore descends from the versions it
            # was sent with, so a second restore of the same backup can still find its base.
            # A version fetched keeps them only when it is the very version they start with (the server already
            # held what was sent); any other is the server's own, and never takes a losing copy's versions.
            replay = connection.execute("SELECT lineage FROM sync_replay WHERE tbl = ? AND key = ?",
                                        (name, key)).fetchone()
            kept = _lineage(replay[0]) if replay is not None else []
            earlier = kept if sent or (kept and kept[0][:2] == [seq, token]) else []
        head = [seq, token, "delete"] if deleted else [seq, token]
        lineage = json.dumps([head, *[pair for pair in earlier if pair[:2] != [seq, token]]][:LINEAGE_LIMIT])
    connection.execute(
        "INSERT INTO sync_seen (tbl, key, seq, lineage) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (tbl, key) DO UPDATE SET seq = excluded.seq, lineage = excluded.lineage",
        (name, key, seq, lineage))
    # Seen in this history: what was kept from an earlier one is no longer needed.
    connection.execute("DELETE FROM sync_replay WHERE tbl = ? AND key = ?", (name, key))


def forget_history(store: Store) -> None:
    """Drop the server's witness, for a server that no longer keeps history (an older version put back). Having
    had it, fetch everything again from the start, keeping every base: losing it may mean an older volume came
    back with that version, whose changes after this computer's cursor would otherwise be missed (independent
    review of F-11). Nothing is sent again."""

    with store.transaction():
        try:
            kept = history(store)
        except SyncError:
            kept = None
        if store.get_meta(HISTORY_KEY) is not None:
            store.connection.execute("DELETE FROM meta WHERE key = ?", (HISTORY_KEY,))
            if kept is None or kept["seq"] > 0:   # the start of a history (a resend) shows nothing was kept
                store.set_meta(CURSOR_KEY, "0")


def move_cursor(store: Store, value: int) -> None:
    """Move the fetch cursor and the cursor the witness covers together (inside the caller's transaction or its
    own), so moving it here is never taken for progress made without the witness."""

    with store.transaction():
        store.set_meta(CURSOR_KEY, str(int(value)))
        kept = history(store)
        if kept is not None:
            store.set_meta(HISTORY_KEY, json.dumps({**kept, "cursor": int(value)}, sort_keys=True))


def history_uncovered(store: Store) -> bool:
    """Whether this computer moved on in the server's history without its witness: the cursor is not the one the
    witness covers, or a row is based on a change after it. Only an older version here does that (it syncs without
    history), and what it fetched or sent may be on a history since put back."""

    kept = history(store)
    if kept is None:
        return False
    if kept.get("cursor") != cursor(store):
        return True
    top = store.connection.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_seen").fetchone()[0]
    return int(top) > kept["seq"]


def changes_since(store: Store, since: int, *, limit: int = 500,
                  witness: object = None, validate_history: bool = False) -> dict[str, Any]:
    """The rows changed after change ``since``, each once and as it is now, oldest change first.

    ``next`` is the number to ask from next time; ``more`` says whether to ask
    again now. Read in one snapshot, so nothing committed meanwhile is missed.
    """

    connection = store.connection
    connection.execute("BEGIN")
    try:
        if validate_history and (history_witness(store) is None or not history_matches(store, witness)):
            return {"history_valid": False, "history_tokens": 1}
        tokens = "c.token" if history_witness(store) is not None else "NULL"
        found = connection.execute(
            f"SELECT c.seq, c.tbl, c.key, c.op, {tokens} FROM changes c WHERE c.seq > ? "
            "AND c.seq = (SELECT MAX(d.seq) FROM changes d WHERE d.tbl = c.tbl AND d.key = c.key) "
            "ORDER BY c.seq LIMIT ?",
            (since, limit + 1),
        ).fetchall()
        more = len(found) > limit
        items: list[dict[str, Any]] = []
        for seq, name, key, op, token in found[:limit]:
            table = SYNCED_TABLES.get(name)
            if table is None:
                continue
            row = read_row(connection, table, key) if op == "upsert" else None
            item: dict[str, Any] = {"seq": seq, "table": name, "key": key, "op": "upsert" if row else "delete"}
            if token is not None:
                item["token"] = token
            if row:
                item["row"] = row
            items.append(item)
        latest = latest_change(store)
        confirmed = history_witness(store)
    finally:
        connection.execute("COMMIT")
    if more:
        next_seq = int(found[limit - 1][0])
    else:
        next_seq = max(since, latest)
    page = {"changes": items, "next": next_seq, "latest": latest, "more": more}
    if confirmed is not None:
        page.update(history_tokens=1, history_valid=True, history=confirmed)
    return page


# A memory's use counts change with every recall; a change to them alone is not news from the server.
_USE_COUNTS = frozenset({"recall_count", "last_used_at"})


def apply_pulled(store: Store, changes: Sequence[dict[str, Any]], *, cursor: int | None = None,
                 hold: list[int] | None = None, set_aside: Sequence[dict[str, Any]] | None = None,
                 history: dict[str, Any] | None = None) -> int:
    """Apply changes that came from the server to this computer's copy, without noting them as its own.

    Returns how many rows here changed (use counts aside). A row with a
    change made here and not sent yet is left alone: it goes to the server
    next, and the server settles which version stays. Rows arrive newest
    change last, so a memory may arrive before the project it belongs to;
    links are checked when the whole batch is in. Columns and tables this
    version does not know (from a newer server) are left out, and so is a
    delete from a table the server never deletes from. Each row's change
    number is kept (``sync_seen``), so a later change sent from here says
    what it was based on. ``cursor``, when given, is where the next fetch
    starts.

    The cursor stays behind a row left alone for an unsent change here
    (review 2026-10-24, F-11b): the server may answer that change from its
    record of an earlier send, without the newer version another computer
    made meanwhile, so the next fetch must bring that version again.
    ``hold`` collects where it stays, across the pages of one fetch.
    ``set_aside``, when given, replaces the rows set aside
    (:func:`keep_set_aside`) in the same transaction as the cursor.
    """

    connection = store.connection
    changed = 0
    hold = [] if hold is None else hold
    redacted: list[tuple[str, str]] = []
    resend: list[tuple[str, str]] = []
    with store.transaction():
        connection.execute("PRAGMA defer_foreign_keys = ON")
        # Read inside the transaction, so a change saved here a moment ago is never overwritten.
        mine = pending_keys(store)
        unsent = unsent_keys(store)
        store.set_meta(APPLYING_KEY, "1")
        for item in changes:
            name = item.get("table")
            table = SYNCED_TABLES.get(name) if isinstance(name, str) else None
            if table is None:
                continue  # shared by a newer server; this version has nowhere to keep it
            key = check_key(item.get("key"))
            if (table.name, key) in mine:
                seq = item.get("seq")
                if (table.name, key) in unsent and isinstance(seq, int) and not isinstance(seq, bool):
                    hold.append(seq - 1)
                continue
            current = read_row(connection, table, key)
            if item.get("op") == "delete":
                if not table.deletable:
                    journal.problem("sync", f"the server sent a delete of {table.name} {key}, which it never "
                                            "makes; the row was kept")
                    continue
                if current is not None:
                    delete_row(connection, table, key)
                    changed += 1
            else:
                row = item.get("row")
                if isinstance(row, dict):
                    row = {name: value for name, value in row.items() if name in table.columns}
                row = check_row(table, key, row, existing=current)
                if keep_set_late_columns(table.name, row, current):
                    # The other side has not got this value yet (it synced with an older version, or an older
                    # server stripped it): kept here, and sent again on the version just received.
                    resend.append((table.name, key))
                # A secret in a reason or finding that reached the server before it screened them (an older
                # version) is redacted here too, and the cleaned row sent back, so every copy loses it. Memory text is left as it came: the store refuses new secrets, not old ones.
                if redact_prose(table, row, current) and store.get_meta(TRACK_KEY) is not None:
                    redacted.append((table.name, key))
                write_row(connection, table, row)
                if current is None or any(current.get(column) != value for column, value in row.items()
                                          if column not in _USE_COUNTS):
                    changed += 1
            seq = item.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                note_seen(connection, table.name, key, seq, item.get("token"), sent=item.get("sent") is True,
                          deleted=item.get("op") == "delete")
        if cursor is not None:
            store.set_meta(CURSOR_KEY, str(int(min([cursor, *hold]))))
        keep_history(store, history)
        if set_aside is not None:
            keep_set_aside(store, set_aside)
        connection.execute("DELETE FROM meta WHERE key = ?", (APPLYING_KEY,))
        for name, key in resend:   # after the version received is noted as seen, so it is the base
            connection.execute("INSERT INTO changes (tbl, key, op) VALUES (?, ?, 'upsert')", (name, key))
        for name, key in redacted:  # sent back without the secret, based on the version fetched
            connection.execute("INSERT INTO changes (tbl, key, op) VALUES (?, ?, 'upsert')", (name, key))
    return changed


def parent_links(table: SyncedTable) -> list[tuple[str, SyncedTable]]:
    """The links from a shared table's rows to the shared rows they belong to: (column, parent table).

    Declared with the table (``SyncedTable.parents``), not read from SQLite's foreign keys, which name only a
    memory's project (review 2026-10-24, F-14).
    """

    return [(column, SYNCED_TABLES[parent]) for column, parent in table.parents]


def parents_of(table: SyncedTable, row: dict[str, Any]) -> list[tuple[str, str]]:
    """The (table, key) of each row this row belongs to."""

    return [(parent.name, row[column]) for column, parent in parent_links(table)
            if isinstance(row.get(column), str) and row[column]]


def successor_of(table: SyncedTable, row: dict[str, Any]) -> str | None:
    """The memory that replaces this one, when it is marked replaced."""

    successor = row.get("superseded_by") if table.name == "records" and row.get("status") == "superseded" else None
    return successor if isinstance(successor, str) and successor else None


def successor_present(store: Store, row: dict[str, Any]) -> bool:
    """Whether the memory that replaces this one (a memory row) is here, so it can be sent."""

    successor = successor_of(SYNCED_TABLES["records"], row)
    return successor is not None and store.connection.execute(
        "SELECT 1 FROM records WHERE id = ?", (successor,)).fetchone() is not None


def depends_on(table: SyncedTable, row: dict[str, Any]) -> list[tuple[str, str]]:
    """What sending this row waits for: its parents, and the memory that replaces it (review finding F8). Only
    for sending; a fetched row waits for its parents alone (``without_parents``)."""

    successor = successor_of(table, row)
    return [*parents_of(table, row), *([("records", successor)] if successor else [])]


def usable(store: Store, changes: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[tuple[dict, str]]]:
    """Split fetched changes into those this version can save and those it cannot, each with the reason.

    One row a newer server shares in a form this version does not accept (such as a new kind of question) is
    set aside on its own, instead of failing the page and every sync after it (review 2026-10-24, F-12).
    """

    good: list[dict[str, Any]] = []
    bad: list[tuple[dict, str]] = []
    for item in changes:
        if not isinstance(item, dict):
            raise SyncError("each fetched change must be an object")
        table = SYNCED_TABLES.get(item.get("table")) if isinstance(item.get("table"), str) else None
        if table is None:
            good.append(item)  # skipped when applied: this version has nowhere to keep it
            continue
        try:
            key = check_key(item.get("key"))
            if item.get("op") != "delete":
                row = item.get("row")
                if isinstance(row, dict):
                    row = {column: value for column, value in row.items() if column in table.columns}
                check_row(table, key, row, existing=read_row(store.connection, table, key))
        except SyncError as exc:
            bad.append((item, str(exc)))
            continue
        good.append(item)
    return good, bad


# Rows fetched from the server that this computer could not save yet, each with what it needs: a newer version of
# KnowItAll2, or a row it belongs to that has not arrived. Kept whole, so nothing is lost when the fetch moves on,
# and tried again at every fetch (review 2026-10-24, F-12).
SET_ASIDE_KEY = "sync.set_aside"


def set_aside(store: Store) -> list[dict[str, Any]]:
    try:
        value = json.loads(store.get_meta(SET_ASIDE_KEY) or "[]")
    except ValueError:
        return []
    return [item for item in value if isinstance(item, dict) and isinstance(item.get("change"), dict)] \
        if isinstance(value, list) else []


def keep_set_aside(store: Store, entries: Sequence[dict[str, Any]]) -> None:
    """Replace the rows set aside, journaling each one newly set aside once."""

    before = {(item["change"].get("table"), item["change"].get("key"), item["change"].get("seq"))
              for item in set_aside(store)}
    with store.transaction():
        store.set_meta(SET_ASIDE_KEY, json.dumps(list(entries), ensure_ascii=False))
    for entry in entries:
        change = entry["change"]
        if (change.get("table"), change.get("key"), change.get("seq")) not in before:
            journal.problem("sync", f"a row from the server was set aside, to be tried again at each sync: "
                                    f"{change.get('table')} {change.get('key')}: {entry.get('reason')}")


def still_wanted(store: Store, change: dict[str, Any]) -> bool:
    """Whether a row set aside earlier may still be saved: nothing newer of it is here or on its way here."""

    table = SYNCED_TABLES.get(change.get("table")) if isinstance(change.get("table"), str) else None
    key, seq = change.get("key"), change.get("seq")
    if table is None or not isinstance(key, str) or (table.name, key) in pending_keys(store):
        return False
    seen = store.connection.execute("SELECT seq FROM sync_seen WHERE tbl = ? AND key = ?", (table.name, key)).fetchone()
    return not (seen is not None and isinstance(seq, int) and seen[0] >= seq)


def without_parents(store: Store, changes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The fetched changes that must wait: their row belongs to a row neither here nor among ``changes``.

    Such as a memory whose project comes on a later page: saving it now
    would break the link, and the whole page with it.
    """

    # Validate before dependency inspection too: malformed foreign keys must not
    # reach hashing or SQLite parameter binding before check_row sees them.
    recognized = []
    for item in changes:
        if not isinstance(item, dict):
            raise SyncError("each fetched change must be an object")
        table = SYNCED_TABLES.get(item.get("table")) if isinstance(item.get("table"), str) else None
        if table is None:
            continue
        key = check_key(item.get("key"))
        if item.get("op") != "delete":
            row = item.get("row")
            if isinstance(row, dict):
                row = {column: value for column, value in row.items() if column in table.columns}
            check_row(table, key, row)
        recognized.append(item)
    changes = recognized
    connection = store.connection
    held: list[dict[str, Any]] = []
    while True:
        waiting = {id(item) for item in held}
        arriving = {(item.get("table"), item.get("key")) for item in changes
                    if item.get("op") != "delete" and id(item) not in waiting}
        found = []
        for item in changes:
            table = SYNCED_TABLES.get(item.get("table")) if isinstance(item.get("table"), str) else None
            row = item.get("row")
            if table is None or item.get("op") == "delete" or not isinstance(row, dict):
                continue
            for column, parent in parent_links(table):
                value = row.get(column)
                if value is None or (parent.name, value) in arriving:
                    continue
                if connection.execute(f"SELECT 1 FROM {parent.name} WHERE {parent.key} = ?",
                                      (value,)).fetchone() is None:
                    found.append(item)
                    break
        if len(found) == len(held):  # a parent that waits holds back its own rows too, until nothing changes
            return found
        held = found


def cursor(store: Store) -> int:
    """Where this computer's next fetch of changes starts."""

    try:
        return int(store.get_meta(CURSOR_KEY) or 0)
    except ValueError:
        return 0


def has_pending(store: Store) -> bool:
    """Whether this computer has changes the server has not accepted yet."""

    return store.connection.execute("SELECT 1 FROM changes LIMIT 1").fetchone() is not None


def unsent_keys(store: Store) -> set[tuple[str, str]]:
    """The rows (table, key) with a change made here that the server has not settled yet."""

    return {(row[0], row[1]) for row in store.connection.execute("SELECT DISTINCT tbl, key FROM changes").fetchall()}


def pending_keys(store: Store) -> set[tuple[str, str]]:
    """The rows a fetch leaves alone: unsent ones, and those the server refused, kept here until resolved."""

    return unsent_keys(store) | {(item["table"], item["key"]) for item in rejections(store)}


REJECTIONS_KEY = "sync.rejected_operations"
ARCHIVED_REJECTIONS_KEY = "sync.archived_rejections"


def rejections(store: Store) -> list[dict[str, Any]]:
    try:
        value = json.loads(store.get_meta(REJECTIONS_KEY) or "[]")
        if not isinstance(value, list) or any(not isinstance(item, dict) or
                not all(key in item for key in ("id", "table", "key")) for item in value):
            raise ValueError("invalid rejection list")
        return value
    except (ValueError, TypeError) as exc:
        raise SyncError("the local rejected-change queue needs repair; it has been preserved") from exc


def quarantine(store: Store, operation: dict, reason: str, *, waits_for: tuple[str, str] | None = None,
               waits_seq: int | None = None, waits: list[list[Any]] | None = None) -> None:
    """Retain terminal refusals locally, without publishing or repeatedly sending poison content.

    ``waits_for`` names the refused row (table, key) this one belongs to: sending it again is retried with it.
    ``waits_seq``: the change of it this one waited for, which a retry of this one alone waits for again.
    ``waits``: every prerequisite still unmet, [table, key, change, what it said], all waited for again on retry.
    """
    from .secrets import redact
    items = [item for item in rejections(store)
             if (item["table"], item["key"]) != (operation["table"], operation["key"])]
    sensitive = contains_secret(json.dumps(operation, ensure_ascii=False))
    entry = {"id": operation["op_id"], "table": operation["table"], "key": operation["key"],
             "reason": redact(str(reason))[:600], "at": journal.utc_now(), "sensitive": sensitive,
             "operation": None if sensitive else operation}
    if waits_for is not None:
        entry["waits_for"] = list(waits_for[:2])
    if isinstance(waits_seq, int):
        entry["waits_seq"] = waits_seq
    if waits:
        entry["waits"] = waits
    items.append(entry)
    store.set_meta(REJECTIONS_KEY, json.dumps(items))


def refused_parent(store: Store, table: SyncedTable, row: dict[str, Any], *,
                   also: Iterable[tuple[str, str]] = ()) -> tuple[str, str] | None:
    """The row this one belongs to that the server refused and that is kept here unresolved, if any.

    Sending the row would only be refused again, every sync, until that row is resolved (review 2026-10-24, F-13).
    ``also``: rows refused in the batch being settled, not yet among the refusals kept here.
    """

    refused = {(item["table"], item["key"]) for item in rejections(store)} | set(also)
    return next((parent for parent in depends_on(table, row) if parent in refused), None)


def resolve_rejection(store: Store, identifier: str, *, retry: bool = False) -> None:
    from .secrets import contains_secret
    items = rejections(store)
    item = next((item for item in items if item["id"] == identifier), None)
    if item is None:
        raise SyncError("no unresolved rejection has that id")
    with store.transaction():
        if retry:
            table = table_for(item["table"])
            current = read_row(store.connection, table, item["key"])
            if current is None or contains_secret(json.dumps(current, ensure_ascii=False)):
                raise SyncError("correct or remove the sensitive/missing local content before retrying")
            again = store.connection.execute("INSERT INTO changes (tbl, key, op) VALUES (?, ?, 'upsert')",
                                             (item["table"], item["key"])).lastrowid
            renewed = {(item["table"], item["key"]): again}
            if item.get("waits_for"):   # retried by itself, it still waits for what it was set aside for
                _wait_again(store, item, again, renewed)
            # The rows set aside because of this one, and those set aside because of them, go again with it, each
            # waiting again for all it waited for: the rows sent again by their new change, the others as before.
            requeued, parents = [], [(item["table"], item["key"])]
            while parents:
                parent = parents.pop()
                for child in items:
                    if tuple(child.get("waits_for") or ()) != parent or child in requeued:
                        continue
                    seq = store.connection.execute("INSERT INTO changes (tbl, key, op) VALUES (?, ?, 'upsert')",
                                                   (child["table"], child["key"])).lastrowid
                    renewed[(child["table"], child["key"])] = seq
                    _wait_again(store, child, seq, renewed)
                    requeued.append(child)
                    parents.append((child["table"], child["key"]))
            items = [old for old in items if old not in requeued]
        else:
            # Dismiss means keep the server's version. Re-fetch it even if our pull cursor passed it.
            move_cursor(store, 0)
        store.set_meta(REJECTIONS_KEY, json.dumps([old for old in items if old["id"] != identifier]))


def clear_rejections(store: Store, operation: dict) -> None:
    """The row was accepted: its own refusal goes. The rows set aside waiting for it stay: what they waited for
    was a change of it the server did not take, which a later accepted version need not hold; they go again when
    the user retries that row (``resolve_rejection``), with every row set aside behind them."""

    items = rejections(store)
    kept = [item for item in items if (item["table"], item["key"]) != (operation["table"], operation["key"])]
    if kept != items:
        store.set_meta(REJECTIONS_KEY, json.dumps(kept))


def archive_rejections(store: Store) -> None:
    """Keep old-server evidence without protecting its rows from a new connection's pulls."""
    items = rejections(store)
    if items:
        previous = json.loads(store.get_meta(ARCHIVED_REJECTIONS_KEY) or "[]")
        store.set_meta(ARCHIVED_REJECTIONS_KEY, json.dumps([*previous, *items]))
        store.set_meta(REJECTIONS_KEY, "[]")


def note_all(store: Store, name: str) -> None:
    """Note every row of one shared table as changed here, in the order they were made, so the next sync sends it."""

    table = table_for(name)
    store.connection.execute(
        f"INSERT INTO changes (tbl, key, op) SELECT ?, t.{table.key}, 'upsert' FROM {table.name} t "
        f"WHERE NOT EXISTS (SELECT 1 FROM changes c WHERE c.tbl = ? AND c.key = t.{table.key}) ORDER BY t.rowid",
        (table.name, table.name),
    )


def server_went_back(store: Store, hello: dict[str, Any]) -> bool:
    """Whether everything here must be sent again: the server's memory went back since this computer last synced
    (a backup put back, a new volume), or it cannot be shown not to have (``resend_reason``)."""

    return resend_reason(store, hello) is not None


def resend_reason(store: Store, hello: dict[str, Any]) -> str | None:
    """Why everything here must be sent again, or None.

    "went_back": the server says its memory went back. Its change numbers
    only grow, so a next fetch that starts past the server's newest change
    says so, with any server; a server that names its epoch says so when the
    epoch differs from the one kept here; and one that checks histories says
    so when this computer's is not on its own.

    "unproven": nothing says the server went back, but this computer cannot
    prove it did not: its first sync with a server that checks histories
    after updating from a version that kept none, or progress an older
    version here made without keeping one. The resend is then a check, not
    a recovery, and the user is told so.
    """

    kept_history = history(store)
    if hello.get("history_valid") is False:
        return "went_back"
    latest = hello.get("latest")
    if isinstance(latest, int) and not isinstance(latest, bool) and cursor(store) > latest:
        return "went_back"
    epoch, kept = hello.get("epoch"), store.get_meta(EPOCH_KEY)
    if isinstance(epoch, str) and bool(epoch) and kept is not None and kept != epoch:
        return "went_back"
    if hello.get("history_tokens") == 1 and history_uncovered(store):
        return "unproven"
    previously_seen = (cursor(store) > 0 or store.get_meta(EPOCH_KEY) is not None or
                       store.connection.execute("SELECT 1 FROM sync_seen LIMIT 1").fetchone() is not None)
    if hello.get("history_tokens") == 1 and kept_history is None and previously_seen:
        return "unproven"  # upgrade: never adopt an unverified positive cursor
    return None


def keep_epoch(store: Store, hello: dict[str, Any]) -> None:
    epoch = hello.get("epoch")
    if isinstance(epoch, str) and epoch and store.get_meta(EPOCH_KEY) != epoch:
        with store.transaction():
            store.set_meta(EPOCH_KEY, epoch)


def send_everything_again(store: Store, *, forget_before: str | None = None) -> None:
    """After the server's memory went back: fetch from the start, and note every shared row to be sent again.

    The server keeps one copy of a row it already has exactly, settles a
    row it has another version of as it settles any change, and gets back
    the rows it lost. What this computer saw of the server's numbers no
    longer holds, so nothing sent is based on them.
    """

    connection = store.connection
    with store.transaction():
        if forget_before is not None:   # waits and settlements past their time go before the waits are reopened
            forget_settled(store, before=forget_before)
        refused = {(item["table"], item["key"]) for item in rejections(store)}
        start = latest_change(store)
        # The server's versions each row here is built on go with it (``sync_replay``): the server honours the
        # newest one it still has, so a change it had accepted on a version it still holds keeps its place, such
        # as an agent bringing back a memory that had run out.
        connection.execute("INSERT OR REPLACE INTO sync_replay (tbl, key, lineage) "
                           "SELECT tbl, key, lineage FROM sync_seen WHERE lineage IS NOT NULL")
        # A deleted row (only receipts are deleted) is sent again as a delete, on the version it ended.
        for name, table in SYNCED_TABLES.items():
            if table.deletable:
                connection.execute(
                    f"INSERT INTO changes (tbl, key, op) SELECT s.tbl, s.key, 'delete' FROM sync_seen s "
                    f"WHERE s.tbl = ? AND NOT EXISTS (SELECT 1 FROM {table.name} t WHERE t.{table.key} = s.key) "
                    f"AND NOT EXISTS (SELECT 1 FROM changes c WHERE c.tbl = s.tbl AND c.key = s.key)", (name,))
        connection.execute("DELETE FROM sync_seen")
        store.set_meta(CURSOR_KEY, "0")
        # The start of a history, which any server's history matches: the next round does not take the missing
        # witness for a first contact and send everything again (independent review of F-11).
        store.set_meta(HISTORY_KEY, json.dumps({"seq": 0, "token": "0", "cursor": 0}, sort_keys=True))
        # Rows fetched but not yet applied here stay set aside: the server may no longer have them, and fetching
        # from the start finds again those it has; their numbers belong to the history before, so they go.
        entries = set_aside(store)
        for entry in entries:
            entry["change"].pop("seq", None)
            entry["change"].pop("token", None)
        store.set_meta(SET_ASIDE_KEY, json.dumps(entries, ensure_ascii=False))
        # How the server settled each change belongs to the history that settled it: a change waiting for one
        # waits for it to be sent again and settled now.
        connection.execute("DELETE FROM change_settled")
        # A wait met before stays met if its prerequisite, sent again, is taken by the server, even saying more
        # than it did then (this computer's own later edit, which the server had taken too); it is set aside only
        # if the server keeps another version or refuses it (independent review of F-11).
        connection.execute("UPDATE change_after SET met = 2 WHERE met = 1")
        for name in SYNCED_TABLES:  # parents first
            if name not in SERVER_WRITTEN_TABLES and name != "observations":
                note_all(store, name)
        # A refused row stays with the refusals, with what it waits for, until it is resolved: sent again now it
        # would go without its prerequisites.
        for table, key in refused:
            connection.execute("DELETE FROM changes WHERE tbl = ? AND key = ? AND seq > ?", (table, key, start))
        # A memory retired here and still to go (sent again, or retired since the last sync) goes after the memory
        # that replaces it: rows are noted oldest first, and a retirement made before the resend kept its earlier
        # change, so the replacement trigger did not see the replacement's change. The server then checks it
        # against the replacement as sent again (independent review of F-11).
        connection.execute(
            "INSERT OR IGNORE INTO change_after (tbl, key, seq, dep_tbl, dep_key, dep_seq, dep_material, kind) "
            "SELECT 'records', r.id, (SELECT MAX(c.seq) FROM changes c WHERE c.tbl = 'records' AND c.key = r.id), "
            "'records', r.superseded_by, "
            "(SELECT MAX(c.seq) FROM changes c WHERE c.tbl = 'records' AND c.key = r.superseded_by), "
            "(SELECT json_array(b.status, b.superseded_by, b.retired_reason, b.text, b.kind, b.verification, b.scope, "
            "b.project_id) FROM records b WHERE b.id = r.superseded_by), 'replacement' "
            "FROM records r WHERE r.status = 'superseded' AND r.superseded_by IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM changes c WHERE c.tbl = 'records' AND c.key = r.id) "
            "AND EXISTS (SELECT 1 FROM changes c WHERE c.tbl = 'records' AND c.key = r.superseded_by)")
        # A maintenance turn's writes sent again count as unsettled until they are settled now; a write that is
        # not sent again (refused) keeps how it settled, so the turn can still finish.
        connection.execute("UPDATE turn_writes SET outcome = NULL WHERE EXISTS (SELECT 1 FROM changes c "
                           "WHERE c.tbl = turn_writes.tbl AND c.key = turn_writes.key)")


def note_parents(store: Store, table: SyncedTable, row: dict[str, Any]) -> None:
    """Note the rows a row belongs to (such as a memory's project) as changed here, when they are here and
    not noted already, so a sync sends them and the row waiting for them on the server can follow.

    A row the server refused is not noted again: it stays with the refusals until it is resolved."""

    connection = store.connection
    refused = {(item["table"], item["key"]) for item in rejections(store)}
    with store.transaction():
        for name, value in depends_on(table, row):   # its parents, and the memory that replaces it (F8)
            parent = SYNCED_TABLES[name]
            if (name, value) in refused:
                continue
            connection.execute(
                f"INSERT INTO changes (tbl, key, op) SELECT ?, {parent.key}, 'upsert' FROM {parent.name} "
                f"WHERE {parent.key} = ? AND NOT EXISTS (SELECT 1 FROM changes WHERE tbl = ? AND key = ?)",
                (parent.name, value, parent.name, value),
            )


def source_id(store: Store) -> str:
    """This database's own id, which makes the ids of the operations it sends."""

    found = store.get_meta(SOURCE_KEY)
    if found:
        return found
    with store.transaction():
        found = store.get_meta(SOURCE_KEY)
        if not found:
            found = "s-" + uuid.uuid4().hex[:12]
            store.set_meta(SOURCE_KEY, found)
    return found


def pending_operations(
    store: Store, *, limit: int = 500, skip: Iterable[tuple[str, str]] = (),
) -> list[dict[str, Any]]:
    """This computer's changes not yet accepted by the server, each row once, as it is now.

    Rows go in the order they first changed, so a project goes before the
    memories filed under it. ``through`` is the last local change each
    covers. ``skip`` leaves out rows (table, key), such as those waiting for
    a project the server does not have yet, so the rows after them can go.

    An operation's id is this database's id, the change number, and a short
    digest of the row: sending the same operation again changes nothing,
    while a change number used again with other content (a database put
    back from an older copy) is a new operation.
    """

    connection = store.connection
    prefix = source_id(store)
    left_out = json.dumps([f"{name}/{key}" for name, key in skip])
    operations = []
    for name, key, through, base, seen_lineage, replay_lineage in connection.execute(
        "SELECT c.tbl, c.key, MAX(c.seq), s.seq, s.lineage, r.lineage FROM changes c "
        "LEFT JOIN sync_seen s ON s.tbl = c.tbl AND s.key = c.key "
        "LEFT JOIN sync_replay r ON r.tbl = c.tbl AND r.key = c.key "
        "WHERE c.tbl || '/' || c.key NOT IN (SELECT value FROM json_each(?)) "
        "GROUP BY c.tbl, c.key ORDER BY MIN(c.seq) LIMIT ?", (left_out, limit),
    ).fetchall():
        table = SYNCED_TABLES.get(name)
        if table is None:
            continue
        row = read_row(connection, table, key)
        digest = hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:10]
        operation: dict[str, Any] = {
            "op_id": f"{prefix}-{through}-{digest}", "table": name, "key": key, "op": "upsert" if row else "delete",
            "through": int(through),
        }
        if base is not None:
            operation["base"] = int(base)
        # The server's versions this copy is built on, for a server whose history was put back (F-11): this
        # history's when it has seen the row, else what was kept from the history before.
        lineage = _lineage(seen_lineage) if base is not None else _lineage(replay_lineage)
        if lineage and (base is None or lineage[0][0] == base):
            operation["lineage"] = lineage
        if row:
            operation["row"] = without_unset_late_columns(name, row)
        operations.append(operation)
    return _replacements_after_theirs(connection, prefix, operations)


def keep_set_late_columns(name: str, row: dict[str, Any], current: dict[str, Any] | None) -> bool:
    """Keep this copy's value of a late column that the received row has unset (``UNSET_LATE_COLUMNS``): an unset
    value never replaces a set one, either way. Returns whether one was kept."""

    unset = UNSET_LATE_COLUMNS.get(name)
    if not unset or current is None:
        return False
    kept = False
    for column, empty in unset.items():
        if column in row and row[column] == empty and current.get(column) not in (empty, None, ""):
            row[column] = current[column]
            kept = True
    return kept


def without_unset_late_columns(name: str, row: dict[str, Any]) -> dict[str, Any]:
    """A row to send, without the late columns that still hold their unset value (``UNSET_LATE_COLUMNS``): the
    server keeps what it has for a column a change leaves out."""

    unset = UNSET_LATE_COLUMNS.get(name)
    if not unset:
        return row
    return {column: value for column, value in row.items() if column not in unset or value != unset[column]}


def refetch_after_upgrade(store: Store) -> bool:
    """Fetch everything again, once, after this computer's version changed what it can keep.

    An older version skips the tables and columns it does not have, and its cursor moves past them; after the
    upgrade they would never arrive. Rows changed here keep their place (a pull leaves them alone). Returns
    whether the cursor went back."""

    from .store import SCHEMA_VERSION

    if store.get_meta(FETCHED_SCHEMA_KEY) == str(SCHEMA_VERSION):
        return False
    with store.transaction():
        went_back = store.get_meta(CURSOR_KEY) not in (None, "0")
        if went_back:
            move_cursor(store, 0)
        store.set_meta(FETCHED_SCHEMA_KEY, str(SCHEMA_VERSION))
    return went_back


def resend_for_new_server_columns(store: Store, columns: dict[str, list[str]]) -> int:
    """Note to send again every row of a table the server now shares more columns of: while it was older, rows
    went without them (``connected._fit``) and were settled. Returns how many rows were noted."""

    if not columns:
        return 0
    try:
        before = json.loads(store.get_meta(SERVER_COLUMNS_KEY) or "null")
    except ValueError:
        before = None
    noted = 0
    with store.transaction():
        if isinstance(before, dict):
            for name, table in SYNCED_TABLES.items():
                had, has = before.get(name), columns.get(name)
                if not isinstance(had, list) or not isinstance(has, list):
                    continue   # a table the server did not share then is still waiting here, whole
                gained = (set(has) - set(had)) & set(table.columns)
                if gained:
                    noted += store.connection.execute(
                        f"INSERT INTO changes (tbl, key, op) SELECT ?, {table.key}, 'upsert' FROM {table.name}",
                        (name,)).rowcount
        store.set_meta(SERVER_COLUMNS_KEY, json.dumps({name: sorted(value) for name, value in columns.items()
                                                      if isinstance(value, list)}, sort_keys=True))
    return noted


def _operation_id(connection: sqlite3.Connection, prefix: str, table: SyncedTable, key: str) -> str | None:
    """The id this row's pending operation has now (``pending_operations``), or None when it has none."""

    through = connection.execute("SELECT MAX(seq) FROM changes WHERE tbl = ? AND key = ?",
                                 (table.name, key)).fetchone()[0]
    if through is None:
        return None
    row = read_row(connection, table, key)
    digest = hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:10]
    return f"{prefix}-{through}-{digest}"


def drop_met_after(store: Store, operations: Sequence[dict[str, Any]]) -> None:
    """Take ``after`` off an operation whose replacement wait is met (or gone) now that the waits were weighed
    (``unmet_dependencies``): the server already holds what it waited for, and a later, unrelated change of the
    replacement must not be named in its place."""

    connection = store.connection
    records = SYNCED_TABLES["records"]
    for operation in operations:
        if "after" not in operation:
            continue
        successor = successor_of(records, operation.get("row") or {})
        if successor is None or connection.execute(
                "SELECT 1 FROM change_after WHERE tbl = 'records' AND key = ? AND seq <= ? AND dep_tbl = 'records' "
                "AND dep_key = ? AND kind = 'replacement' AND met IN (0, 2)",
                (operation["key"], operation["through"], successor)).fetchone() is None:
            del operation["after"]


def _replacements_after_theirs(connection: sqlite3.Connection, prefix: str,
                               operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A memory marked replaced names the change of its replacement still to send (``after``), and goes after it
    when both are in the batch: the server takes the step only once that change is accepted (review finding F8)."""

    records = SYNCED_TABLES["records"]
    ordered = list(operations)
    for operation in operations:
        successor = successor_of(records, operation.get("row") or {}) if operation["table"] == "records" else None
        if successor is None:
            continue
        noted = connection.execute("SELECT content FROM retired_into WHERE key = ? AND successor = ?",
                                   (operation["key"], successor)).fetchone()
        if noted is not None:   # what the replacement said when this memory was replaced by it
            operation["successor_content"] = json.loads(noted[0])
        # Only the replacement's change the retirement was made against (its edge, noted then) is waited for on
        # the server; a later edit of the replacement is not, so losing that edit to a newer one elsewhere does
        # not refuse the retirement.
        waited = connection.execute(
            "SELECT 1 FROM change_after WHERE tbl = 'records' AND key = ? AND seq <= ? AND dep_tbl = 'records' "
            "AND dep_key = ? AND kind = 'replacement' AND met IN (0, 2)", (operation["key"], operation["through"], successor)
        ).fetchone()
        after = _operation_id(connection, prefix, records, successor) if waited else None
        if after is None:
            continue
        operation["after"] = after
        theirs = next((index for index, item in enumerate(ordered)
                       if item["table"] == "records" and item["key"] == successor), None)
        if theirs is not None and theirs > ordered.index(operation):
            ordered.remove(operation)
            ordered.insert(ordered.index(next(item for item in ordered
                                              if item["table"] == "records" and item["key"] == successor)) + 1,
                           operation)
    return ordered


TURN_TRIGGER = "turn_writes_capture"


def capture_turn_writes(store: Store) -> str:
    """Note each change this store's own connection makes from now on as the maintenance turn's (review finding
    F5, 2026-12-02), and return the turn's id. A temporary trigger notes it with the change, in the same write, so
    another process's changes (an agent's chat) are never taken for the turn's. Each sync records how the server
    settled them (``settle_turn_writes``), whichever process sends them. An earlier turn's notes go."""

    turn = uuid.uuid4().hex[:16]
    connection = store.connection
    with store.transaction():
        connection.execute("DELETE FROM turn_writes")
    connection.execute(f"DROP TRIGGER IF EXISTS temp.{TURN_TRIGGER}")
    # What a memory's change says that matters (_MATERIAL), so a version sent later can be told from it.
    material = "json_array(" + ", ".join(f"r.{column}" for column in _MATERIAL) + ")"
    connection.execute(
        f"CREATE TEMP TRIGGER {TURN_TRIGGER} AFTER INSERT ON changes BEGIN "
        f"INSERT OR IGNORE INTO turn_writes (seq, turn, tbl, key, material) VALUES (NEW.seq, '{turn}', NEW.tbl, "
        f"NEW.key, (SELECT {material} FROM records r WHERE NEW.tbl = 'records' AND r.id = NEW.key)); END"
    )

    def depend_within(start: int) -> None:
        # What else the turn wrote with a memory's change in one transaction (a review's receipt, a recheck it
        # deleted) waits for that change: published without it, it would tell the next holder the work was done.
        # A row written again here waits for this transaction's changes, not for those an earlier write of it did.
        connection.execute(
            "DELETE FROM change_after WHERE kind = 'exact' AND EXISTS (SELECT 1 FROM turn_writes d WHERE d.turn = ? "
            "AND d.seq > ? AND d.tbl != 'records' AND d.tbl = change_after.tbl AND d.key = change_after.key "
            "AND change_after.seq < d.seq)", (turn, start))
        connection.execute(
            "INSERT OR IGNORE INTO change_after (tbl, key, seq, dep_tbl, dep_key, dep_seq, dep_material) "
            "SELECT d.tbl, d.key, d.seq, 'records', r.key, r.seq, r.material FROM turn_writes d JOIN turn_writes r "
            "ON r.turn = d.turn AND r.tbl = 'records' AND r.seq > ? "
            "WHERE d.turn = ? AND d.seq > ? AND d.tbl != 'records'", (start, turn, start))

    store.before_commit = depend_within
    return turn


def stop_capture(store: Store) -> None:
    store.connection.execute(f"DROP TRIGGER IF EXISTS temp.{TURN_TRIGGER}")
    store.before_commit = None


# A memory's columns that say what it is, as opposed to labels and bookkeeping (``capture_turn_writes``).
_MATERIAL = ("status", "superseded_by", "retired_reason", "text", "kind", "verification", "scope", "project_id")
# Of those, what a memory says and where, which is all a memory replaced by it needs to be on the server: the
# server checks the rest of the chain (``exchange._check_replacement``).
_CONTENT = tuple(_MATERIAL.index(column) for column in ("text", "kind", "scope", "project_id"))


def _content(material: str | None) -> list[Any] | None:
    if not material:
        return None
    values = json.loads(material)
    return [values[index] for index in _CONTENT] if isinstance(values, list) and len(values) == len(_MATERIAL) \
        else None


def settle_turn_writes(store: Store, operation: dict[str, Any], outcome: str,
                       kept: dict[str, Any] | None = None) -> None:
    """How the server settled the changes this operation carried: accepted, overridden (it kept a newer version,
    or what was sent no longer said what the turn wrote), or refused (set aside here). Kept for every change
    (``change_settled``, what a change waiting for it reads) and for a maintenance turn's (``turn_writes``).
    ``kept``: the version the server holds, when its answer gives it (a copy folded into the same memory saved
    elsewhere is held as replaced), which is what counts over the version sent."""

    through = operation.get("through")
    if not isinstance(through, int):
        return
    connection = store.connection
    row = kept if isinstance(kept, dict) else operation.get("row")
    # What the server holds of the version sent, so a change that waits for an earlier one of the row can tell
    # whether the server got what it waited for, or a version changed since (coalesced into one send).
    sent = (json.dumps([row.get(column) for column in _MATERIAL])
            if operation["table"] == "records" and isinstance(row, dict) else None)
    connection.execute("INSERT OR REPLACE INTO change_settled (tbl, key, through, outcome, material) "
                       "VALUES (?, ?, ?, ?, ?)", (operation["table"], operation["key"], through, outcome, sent))
    if outcome == "accepted" and sent is not None:
        # The server took this computer's version of a memory others here were replaced by: what they are checked
        # against on the server is now these words. The check is for another computer changing the replacement,
        # not this one; after a backup from before a retirement is put back, the retirement goes against them
        # (independent review of F-11).
        connection.execute("UPDATE retired_into SET content = ? WHERE successor = ?",
                           (json.dumps(_content(sent)), operation["key"]))
    turns = outcome
    if outcome == "accepted" and operation["table"] == "records" and isinstance(row, dict):
        # The version sent is the row as it was at the sync: a later change made here (the user restoring it in
        # the app) may have undone what the turn wrote, which then never reached the server.
        latest = connection.execute(
            "SELECT material, seq FROM turn_writes WHERE tbl = 'records' AND key = ? AND seq <= ? "
            "AND outcome IS NULL ORDER BY seq DESC LIMIT 1", (operation["key"], through)).fetchone()
        if latest is not None and latest[0] is not None and json.loads(latest[0]) != [row.get(column)
                                                                                      for column in _MATERIAL]:
            turns = "overridden"
            # The same outcome for what waits for the turn's change (a receipt written with it): that change never
            # reached the server; the later change that undid it did.
            # What the server holds stays with it: a memory replaced by this one may still find its words there
            # (folded into the same memory saved elsewhere), while a receipt waiting for the exact write does not.
            connection.execute("INSERT OR REPLACE INTO change_settled (tbl, key, through, outcome, material) "
                               "VALUES ('records', ?, ?, 'overridden', ?)", (operation["key"], latest[1], sent))
    connection.execute(
        "UPDATE turn_writes SET outcome = ? WHERE tbl = ? AND key = ? AND seq <= ? AND outcome IS NULL",
        (turns, operation["table"], operation["key"], through))
    if outcome == "refused":   # set aside, with its waits kept in the refusal (``quarantine``)
        connection.execute("DELETE FROM change_after WHERE tbl = ? AND key = ? AND seq <= ?",
                           (operation["table"], operation["key"], through))
    else:
        # Settled: its waits stay, met, while it could be sent again after the server's history is put back
        # (``send_everything_again`` makes them waited for again; ``forget_settled`` lets them go with the
        # settlement), so a receipt replayed then still waits for its edit.
        connection.execute("UPDATE change_after SET met = 1 WHERE tbl = ? AND key = ? AND seq <= ?",
                           (operation["table"], operation["key"], through))


def forget_settled(store: Store, *, before: str) -> None:
    """Old settlements go, except those a change still waiting for one may need: one it waits for, or any a row
    set aside waits for (read again when it is retried), whatever became of the row that made it."""

    named = set()
    for item in rejections(store):
        for needed in [item.get("waits_for"), *(item.get("waits") or [])]:
            if isinstance(needed, list) and len(needed) >= 2:
                named.add(f"{needed[0]}/{needed[1]}")
    named = sorted(named)
    # A met wait goes once its own row's settlement is old: a restore older than that replays it without it.
    store.connection.execute(
        "DELETE FROM change_after WHERE met = 1 AND EXISTS (SELECT 1 FROM change_settled s WHERE s.tbl = "
        "change_after.tbl AND s.key = change_after.key AND s.through >= change_after.seq AND s.at < ?)", (before,))
    store.connection.execute(
        "DELETE FROM change_settled WHERE at < ? AND NOT EXISTS (SELECT 1 FROM change_after a "
        "WHERE a.dep_tbl = change_settled.tbl AND a.dep_key = change_settled.key) "
        "AND change_settled.tbl || '/' || change_settled.key NOT IN (SELECT value FROM json_each(?))",
        (before, json.dumps(named)))


def _wait_again(store: Store, item: dict[str, Any], seq: int, renewed: dict[tuple[str, str], int]) -> None:
    """The set-aside row ``item``, sent again as change ``seq``, waits again for every prerequisite it had
    (``waits``): the exact change and what it said, or, for a row sent again in the same retry (``renewed``),
    its new change; a later edit of a prerequisite the server accepted is no stand-in. An entry from before kept only the row it waits for: its latest change the server did not take."""

    connection = store.connection
    waits = item.get("waits")
    if not waits and item.get("waits_for"):
        dep_tbl, dep_key = item["waits_for"][:2]
        dep_seq = item.get("waits_seq")
        if dep_seq is None:
            dep_seq = connection.execute("SELECT MAX(through) FROM change_settled WHERE tbl = ? AND key = ? "
                                         "AND outcome != 'accepted'", (dep_tbl, dep_key)).fetchone()[0]
        waits = [[dep_tbl, dep_key, dep_seq, None]]
    for dep_tbl, dep_key, dep_seq, dep_material, *rest in waits or ():
        dep_seq = renewed.get((dep_tbl, dep_key), dep_seq)
        if dep_seq is not None:
            connection.execute(
                "INSERT OR IGNORE INTO change_after (tbl, key, seq, dep_tbl, dep_key, dep_seq, dep_material, kind) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (item["table"], item["key"], seq, dep_tbl, dep_key, dep_seq,
                                                    dep_material, rest[0] if rest else "exact"))


def unmet_dependencies(store: Store, operations: Sequence[dict[str, Any]]
                       ) -> tuple[list[tuple[dict[str, Any], tuple[str, str]]], list[dict[str, Any]]]:
    """Of these operations, those to set aside because a change they wait for (``change_after``) was refused or
    overridden, each with that row; and those to hold back until a change they wait for is settled. A change
    they wait for that is neither settled nor waiting to go (settled by an older version) counts as accepted,
    unless it is among the refusals."""

    connection = store.connection
    refused = {(item["table"], item["key"]) for item in rejections(store)}
    blocked, held = [], []
    for operation in operations:
        through = operation.get("through")
        if not isinstance(through, int):
            continue
        waits = connection.execute(
            "SELECT seq, dep_tbl, dep_key, dep_seq, dep_material, kind, met FROM change_after WHERE tbl = ? "
            "AND key = ? AND seq <= ? AND met IN (0, 2)", (operation["table"], operation["key"], through)).fetchall()
        verdict = None
        row = operation.get("row") if isinstance(operation.get("row"), dict) else {}
        for seq, dep_tbl, dep_key, dep_seq, dep_material, kind, reopened in waits:
            if kind == "replacement" and not (row.get("status") == "superseded" and row.get("superseded_by") == dep_key):
                # Its version no longer is replaced by that memory (brought back, or replaced by another): the
                # wait belonged to the version that made it.
                connection.execute("DELETE FROM change_after WHERE tbl = ? AND key = ? AND seq = ? AND dep_tbl = ? "
                                   "AND dep_key = ?", (operation["table"], operation["key"], seq, dep_tbl, dep_key))
                continue
            settled = connection.execute(
                "SELECT outcome, material FROM change_settled WHERE tbl = ? AND key = ? AND through >= ? "
                "ORDER BY through", (dep_tbl, dep_key, dep_seq)).fetchall()
            found = settled[0] if settled else None
            if found is not None and reopened == 2:
                # Met before the server's history was put back: met again if any version of it sent again was
                # taken, and for a replacement also if the server holds the same words; otherwise set aside.
                accepted = [material for outcome, material in settled if outcome == "accepted"]
                taken = bool(accepted) or (
                    kind == "replacement" and _content(dep_material) is not None and any(
                        outcome != "refused" and _content(material) == _content(dep_material)
                        for outcome, material in settled))
                found = ("accepted", None) if taken else (found[0] if found[0] != "accepted" else "overridden", None)
            elif found is not None and kind == "replacement" and _content(dep_material) is not None:
                # A memory replaced by it needs what it said there in use, however the server holds it (folded
                # into the same memory saved elsewhere, a newer version saying the same): met when a version the
                # server took or kept says it; the server checks the chain.
                met = any(outcome != "refused" and _content(material) == _content(dep_material)
                          for outcome, material in settled)
                found = ("accepted", None) if met else (found[0] if found[0] != "accepted" else "overridden", None)
            elif found is not None and dep_material:
                # A write that must have reached the server as it was (a receipt's): the version the server holds
                # must say exactly what was waited for, now or in a later version it took (a retry).
                if found[0] == "accepted" and found[1] and json.loads(dep_material) != json.loads(found[1]):
                    found = ("overridden", found[1])
                if found[0] != "accepted" and any(
                        outcome == "accepted" and material and json.loads(material) == json.loads(dep_material)
                        for outcome, material in settled[1:]):
                    found = ("accepted", None)
            if found is None and connection.execute(
                    "SELECT 1 FROM changes WHERE tbl = ? AND key = ?", (dep_tbl, dep_key)).fetchone() is not None:
                # Not settled, and a change of it is still to go: the one waited for, or a later one carrying it
                # (all of a row's changes go as one), such as everything sent again after the server's history
                # was put back, when the earlier settlements no longer count.
                verdict = verdict or ("held", None)
                continue
            outcome = found[0] if found else ("refused" if (dep_tbl, dep_key) in refused else "accepted")
            if outcome == "accepted":
                # Met: marked, and kept until this change is settled (``settle_turn_writes``), so a history put
                # back before then makes it waited for again (``send_everything_again``); while met it neither
                # holds this change nor names a later change of its prerequisite for the server (F-11 reviews).
                connection.execute("UPDATE change_after SET met = 1 WHERE tbl = ? AND key = ? AND seq = ? "
                                   "AND dep_tbl = ? AND dep_key = ?",
                                   (operation["table"], operation["key"], seq, dep_tbl, dep_key))
            else:
                verdict = ("blocked", (dep_tbl, dep_key, dep_seq))
                break
        if verdict and verdict[0] == "blocked":
            # Every prerequisite not yet met goes with it, each the exact change and what it said, so a retry of
            # any one of them never lets it go while another is still unmet.
            remaining = [list(row) for row in connection.execute(
                "SELECT dep_tbl, dep_key, dep_seq, dep_material, kind FROM change_after WHERE tbl = ? AND key = ? "
                "AND seq <= ?", (operation["table"], operation["key"], through))]
            blocked.append((operation, verdict[1], remaining))
        elif verdict:
            held.append(operation)
    return blocked, held


def turn_outcome(store: Store, turn: str) -> dict[str, int]:
    """How many of the turn's changes are pending, accepted, overridden and refused."""

    found = dict(store.connection.execute(
        "SELECT COALESCE(outcome, 'pending'), COUNT(*) FROM turn_writes WHERE turn = ? GROUP BY 1", (turn,)))
    return {name: int(found.get(name, 0)) for name in ("pending", "accepted", "overridden", "refused")}


def forget_turn_writes(store: Store, turn: str) -> None:
    with store.transaction():
        store.connection.execute("DELETE FROM turn_writes WHERE turn = ?", (turn,))


def acknowledge(
    store: Store, operations: Sequence[dict[str, Any]], *, seen: Sequence[tuple[Any, ...]] = (),
) -> None:
    """Forget the local changes the server accepted (or settled) in these operations.

    ``seen`` holds (table, key, change number) for rows the server applied
    and numbered, kept like a fetched row's (``sync_seen``): the next change
    sent from here, by any agent's key, is then based on that version.
    """

    with store.transaction():
        for operation in operations:
            store.connection.execute(
                "DELETE FROM changes WHERE tbl = ? AND key = ? AND seq <= ?",
                (operation["table"], operation["key"], operation["through"]),
            )
        for name, key, seq, *more in seen:
            note_seen(store.connection, name, key, seq, more[0] if more else None, sent=True,
                      deleted=len(more) > 1 and more[1] == "delete")
