"""The KnowItAll2 server: one memory shared by agents on several computers.

It runs the same code as every computer, started as ``knowitall2
serve-http``, usually in the container from ``deploy/``. It owns the only
copy of the shared memory; computers keep their own copy and exchange
changes with it (``sync``). It never calls a model: learning stays on the
computers, which send what they learned.

- ``accounts``: agents' connections, their keys, and one-time join codes.
- ``admin``: the one admin account, its sessions, and the ways back in.
- ``exchange``: changes in and out, usage, the maintenance lease, and full
  copies for new computers.
- ``backups``: the daily backup.
- ``programs``: other programs' connections, each with only the rights its
  owner chose, and the memories shared with them.
- ``devices`` and ``dashboard``: what each computer reports about itself, and
  the dashboard page that shows them with the shared memory.
- ``web``: the web service agents use; ``admin_routes`` and ``static/``
  add the admin page.

See ``docs/multi-machine-design.md``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..store import Store
from ..sync import set_tracking

API_VERSION = 1

_SERVER_SCHEMA = """
CREATE TABLE IF NOT EXISTS server_connections (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    agent TEXT,
    computer TEXT,
    version TEXT,
    key_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT,
    removed_at TEXT
);
CREATE TABLE IF NOT EXISTS server_join_codes (
    id TEXT PRIMARY KEY,
    code_hash TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    cancelled_at TEXT,
    connection_id TEXT
);
CREATE TABLE IF NOT EXISTS server_applied (
    op_id TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL,
    result TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS server_applied_by_time ON server_applied (at);
CREATE TABLE IF NOT EXISTS server_leases (
    name TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL,
    until TEXT NOT NULL,
    grant_id TEXT
);
CREATE TABLE IF NOT EXISTS server_admin (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    recovery_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS server_sessions (
    token_hash TEXT PRIMARY KEY,
    form TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS server_resets (
    value_hash TEXT PRIMARY KEY,
    used_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS server_conflicts (
    seq INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    tbl TEXT NOT NULL,
    key TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    incoming TEXT NOT NULL,
    kept TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS server_reports (
    connection_id TEXT PRIMARY KEY,
    at TEXT NOT NULL,
    report TEXT NOT NULL
);
-- Other programs (``programs``). In tables of their own, so an agent's route, also of an older server that opens
-- this database again, never takes a program's code or key.
CREATE TABLE IF NOT EXISTS server_programs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    rights TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT,
    removed_at TEXT
);
CREATE TABLE IF NOT EXISTS server_program_codes (
    id TEXT PRIMARY KEY,
    code_hash TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    rights TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    cancelled_at TEXT,
    program_id TEXT
);
-- Sharing holds for the exact words (text_hash). shared_by is a person or a program.
CREATE TABLE IF NOT EXISTS server_shared (
    record_id TEXT PRIMARY KEY,
    text_hash TEXT NOT NULL,
    shared_at TEXT NOT NULL,
    shared_by TEXT NOT NULL
);
-- Keep selected shares out of server_shared so even an older server cannot read them as global.
CREATE TABLE IF NOT EXISTS server_shared_to (
    program_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    shared_at TEXT NOT NULL,
    shared_by TEXT NOT NULL,
    PRIMARY KEY (program_id, record_id)
);
CREATE INDEX IF NOT EXISTS server_shared_to_record ON server_shared_to(record_id);
-- What each program added, for how much it may add in a day. Ending a lesson's sharing changes nothing here.
CREATE TABLE IF NOT EXISTS server_program_lessons (
    record_id TEXT PRIMARY KEY,
    program_id TEXT NOT NULL,
    added_at TEXT NOT NULL
);
-- "Update now" from the dashboard: computer is a computer's name, or NULL for every computer.
CREATE TABLE IF NOT EXISTS server_update_requests (
    id TEXT PRIMARY KEY,
    computer TEXT,
    requested_by TEXT NOT NULL,
    requested_at TEXT NOT NULL
);
"""


# Each change the server numbers gets a random token, so a computer can tell the history it saw from another one
# reusing the same numbers (a whole volume put back, review finding F-11). Only the server has them: a computer only
# keeps and echoes the server's (``sync.keep_history``), so its own database and older versions are untouched, and
# an older server image can still open this one (it keeps writing tokens through the trigger, which it never drops).
# ``token_at`` is when the change was numbered, for how long a superseded one is kept (``exchange.tidy``); ``at`` can
# be an earlier time kept from the version it repeats.
HISTORY_TRIGGER = "server_change_token"
_HISTORY_TRIGGER_SQL = (
    f"CREATE TRIGGER IF NOT EXISTS {HISTORY_TRIGGER} AFTER INSERT ON changes BEGIN "
    "UPDATE changes SET token = lower(hex(randomblob(16))), token_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') "
    "WHERE seq = NEW.seq; END"
)


def ensure_history_tokens(store: Store) -> None:
    """Give the server's changes their history tokens, once: the columns, a token for every change without one, and
    the trigger that gives each new change its own. Nothing is written when they are in place."""

    connection = store.connection

    def in_place() -> bool:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(changes)")}
        return {"token", "token_at"} <= columns and connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = ?", (HISTORY_TRIGGER,)).fetchone() is not None

    if in_place():
        return
    with store.transaction():
        if in_place():   # another request did it first
            return
        columns = {row[1] for row in connection.execute("PRAGMA table_info(changes)")}
        for column in ("token", "token_at"):
            if column not in columns:
                connection.execute(f"ALTER TABLE changes ADD COLUMN {column} TEXT")
        # Changes made while the trigger was missing (a backup from before it put back) get theirs now.
        connection.execute("UPDATE changes SET token = lower(hex(randomblob(16))) WHERE token IS NULL")
        connection.execute("UPDATE changes SET token_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') "
                           "WHERE token_at IS NULL")
        connection.execute(_HISTORY_TRIGGER_SQL)


def open_store(path: Path) -> Store:
    """Open the server's database: the memory store, its own tables, history tokens, and change numbering on."""

    store = Store.open(path)
    try:
        store.connection.executescript(_SERVER_SCHEMA)
        ensure_history_tokens(store)
        # Leases from before grants (0.12.16) gain the column; their turns have no grant.
        columns = {row[1] for row in store.connection.execute("PRAGMA table_info(server_leases)")}
        if "grant_id" not in columns:
            store.connection.execute("ALTER TABLE server_leases ADD COLUMN grant_id TEXT")
        if store.get_meta("changes.track") is None:
            set_tracking(store, True)
    except BaseException:
        store.close()
        raise
    return store


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def later(now: str, *, seconds: float) -> str:
    return iso(parse_iso(now) + timedelta(seconds=seconds))
