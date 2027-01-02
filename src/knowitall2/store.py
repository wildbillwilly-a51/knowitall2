"""Local SQLite storage with full-text search for KnowItAll2 memories."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import EllipsisType
from typing import Any, Iterator, Sequence

from .identity import ProjectIdentity
from .secrets import find_secrets, redact

SCHEMA_VERSION = 5
# The tag of a memory a question is checking (``memory.DISPUTED_TAG``); closing the question takes it off.
DISPUTED = "disputed"

# Statements that bring an existing database up to each schema version. A new
# database gets the current schema directly from _SCHEMA.
_MIGRATIONS: dict[int, tuple[str, ...]] = {
    2: (
        "ALTER TABLE records ADD COLUMN recall_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE records ADD COLUMN last_used_at TEXT",
    ),
    3: ("ALTER TABLE records ADD COLUMN source_computer TEXT",),
    # The Inventory's asset record for each system (docs/inventory-design.md), and the memories it was filled from.
    4: (
        "ALTER TABLE systems ADD COLUMN asset TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE systems ADD COLUMN asset_from TEXT",
        # What linked sources (LibreNMS, vCenter) report, polled without a model (docs/sources-design.md).
        """CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    origin TEXT NOT NULL,
    name TEXT NOT NULL,
    system_id TEXT,
    data TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    seen_at TEXT,
    gone_at TEXT
)""",
        "CREATE INDEX IF NOT EXISTS observations_by_system ON observations (system_id)",
    ),
    # Identity of what sources report (docs/source-identity-design.md, phase 1): each link's heartbeat, each
    # record's binding to its source, typed identifiers, relations, assertions and memory links; and, kept on
    # the polling computer only, the list values waiting for a second poll.
    5: tuple(statement.strip() for statement in """CREATE TABLE IF NOT EXISTS source_links (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    kind TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    interval_minutes INTEGER NOT NULL,
    revision TEXT NOT NULL,
    reviewed TEXT NOT NULL DEFAULT '',
    poll INTEGER NOT NULL DEFAULT 0,
    complete_at TEXT,
    coverage TEXT NOT NULL DEFAULT '{}',
    coverage_digest TEXT NOT NULL DEFAULT '',
    failing TEXT NOT NULL DEFAULT '[]',
    error TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_bindings (
    id TEXT PRIMARY KEY,
    link_id TEXT NOT NULL,
    record_set TEXT NOT NULL,
    native_key TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    revision TEXT NOT NULL DEFAULT '',
    observation_id TEXT NOT NULL,
    system_id TEXT,
    decision TEXT,
    reason TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    inactive_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS source_bindings_by_observation ON source_bindings (observation_id);
CREATE INDEX IF NOT EXISTS source_bindings_by_link ON source_bindings (link_id, record_set, native_key);
CREATE TABLE IF NOT EXISTS identifiers (
    id TEXT PRIMARY KEY,
    binding_id TEXT NOT NULL,
    type TEXT NOT NULL,
    value TEXT NOT NULL,
    carried TEXT NOT NULL DEFAULT '',
    part TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    suspended_at TEXT,
    gone_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS identifiers_by_value ON identifiers (type, value);
CREATE INDEX IF NOT EXISTS identifiers_by_binding ON identifiers (binding_id);
CREATE TABLE IF NOT EXISTS relations (
    id TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    type TEXT NOT NULL,
    object TEXT NOT NULL,
    provenance TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    ended_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS relations_by_subject ON relations (subject);
CREATE INDEX IF NOT EXISTS relations_by_object ON relations (object);
CREATE TABLE IF NOT EXISTS assertions (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    object TEXT NOT NULL,
    by_whom TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    withdrawn_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_links (
    id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL,
    system_id TEXT NOT NULL,
    role TEXT NOT NULL,
    by_whom TEXT NOT NULL,
    created_at TEXT NOT NULL,
    removed_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_links_by_system ON memory_links (system_id);
CREATE TABLE IF NOT EXISTS source_pending (
    observation_id TEXT NOT NULL,
    field TEXT NOT NULL,
    revision TEXT NOT NULL,
    value TEXT NOT NULL,
    poll INTEGER NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (observation_id, field)
);""".split(";") if statement.strip()),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    remote TEXT,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_paths (
    project_id TEXT NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (project_id, path)
);
CREATE TABLE IF NOT EXISTS records (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    subjects TEXT NOT NULL,
    tags TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('global', 'project')),
    project_id TEXT REFERENCES projects (id),
    status TEXT NOT NULL CHECK (status IN ('active', 'superseded', 'retired')),
    verification TEXT NOT NULL CHECK (verification IN ('user_stated', 'observed', 'unverified')),
    source_kind TEXT NOT NULL,
    source_agent TEXT,
    source_session TEXT,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    confirmed_at TEXT,
    superseded_by TEXT,
    retired_reason TEXT,
    recall_count INTEGER NOT NULL DEFAULT 0,
    last_used_at TEXT,
    source_computer TEXT,
    CHECK ((scope = 'project') = (project_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS records_by_scope ON records (status, scope, project_id);
CREATE INDEX IF NOT EXISTS records_by_hash ON records (content_hash, status);
CREATE INDEX IF NOT EXISTS records_by_successor ON records (superseded_by, status);
CREATE INDEX IF NOT EXISTS records_by_session ON records (source_session, status);
-- Local write revisions for corrections. Updating a record can repeat its original content and timestamp.
-- The revision changes in the same transaction as the record, including updates applied by sync.
CREATE TRIGGER IF NOT EXISTS correction_revision_insert AFTER INSERT ON records BEGIN
    INSERT INTO meta (key, value) VALUES ('correction.revision.' || NEW.id, lower(hex(randomblob(16))))
    ON CONFLICT (key) DO UPDATE SET value = excluded.value;
END;
CREATE TRIGGER IF NOT EXISTS correction_revision_update AFTER UPDATE OF
    text, kind, scope, project_id, status, verification, confirmed_at, updated_at, subjects, tags ON records BEGIN
    INSERT INTO meta (key, value) VALUES ('correction.revision.' || NEW.id, lower(hex(randomblob(16))))
    ON CONFLICT (key) DO UPDATE SET value = excluded.value;
END;
CREATE TRIGGER IF NOT EXISTS correction_revision_delete AFTER DELETE ON records BEGIN
    DELETE FROM meta WHERE key = 'correction.revision.' || OLD.id;
END;
CREATE TABLE IF NOT EXISTS usage (
    seq INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('recall', 'briefing')),
    agent TEXT,
    project_id TEXT,
    query TEXT,
    result_count INTEGER NOT NULL,
    result_ids TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_by_time ON usage (at);
CREATE TABLE IF NOT EXISTS usage_totals (
    record_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    uses INTEGER NOT NULL,
    PRIMARY KEY (record_id, operation)
);
CREATE TABLE IF NOT EXISTS questions (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    prompt TEXT NOT NULL,
    record_ids TEXT NOT NULL,
    options TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'answered')),
    created_at TEXT NOT NULL,
    answered_at TEXT,
    answer TEXT
);
CREATE INDEX IF NOT EXISTS questions_by_status ON questions (status, seq);
CREATE TABLE IF NOT EXISTS reviews (
    fingerprint TEXT PRIMARY KEY,
    scope_key TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('reviewed', 'failed')),
    failures INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS reviews_by_scope ON reviews (scope_key, outcome, reviewed_at);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    outcome TEXT,
    agent TEXT,
    project_id TEXT,
    session TEXT,
    run_id TEXT,
    summary TEXT NOT NULL,
    record_ids TEXT NOT NULL DEFAULT '[]',
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_by_time ON events (at);
CREATE INDEX IF NOT EXISTS events_by_kind ON events (kind, at);
CREATE INDEX IF NOT EXISTS events_by_run ON events (run_id);
CREATE TABLE IF NOT EXISTS systems (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    area TEXT NOT NULL,
    kind TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    gaps TEXT NOT NULL DEFAULT '[]',
    profiled TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    asset TEXT NOT NULL DEFAULT '',
    asset_from TEXT
);
CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    origin TEXT NOT NULL,
    name TEXT NOT NULL,
    system_id TEXT,
    data TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    seen_at TEXT,
    gone_at TEXT
);
CREATE INDEX IF NOT EXISTS observations_by_system ON observations (system_id);
CREATE TABLE IF NOT EXISTS source_links (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    kind TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    interval_minutes INTEGER NOT NULL,
    revision TEXT NOT NULL,
    reviewed TEXT NOT NULL DEFAULT '',
    poll INTEGER NOT NULL DEFAULT 0,
    complete_at TEXT,
    coverage TEXT NOT NULL DEFAULT '{}',
    coverage_digest TEXT NOT NULL DEFAULT '',
    failing TEXT NOT NULL DEFAULT '[]',
    error TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_bindings (
    id TEXT PRIMARY KEY,
    link_id TEXT NOT NULL,
    record_set TEXT NOT NULL,
    native_key TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    revision TEXT NOT NULL DEFAULT '',
    observation_id TEXT NOT NULL,
    system_id TEXT,
    decision TEXT,
    reason TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    inactive_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS source_bindings_by_observation ON source_bindings (observation_id);
CREATE INDEX IF NOT EXISTS source_bindings_by_link ON source_bindings (link_id, record_set, native_key);
CREATE TABLE IF NOT EXISTS identifiers (
    id TEXT PRIMARY KEY,
    binding_id TEXT NOT NULL,
    type TEXT NOT NULL,
    value TEXT NOT NULL,
    carried TEXT NOT NULL DEFAULT '',
    part TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    suspended_at TEXT,
    gone_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS identifiers_by_value ON identifiers (type, value);
CREATE INDEX IF NOT EXISTS identifiers_by_binding ON identifiers (binding_id);
CREATE TABLE IF NOT EXISTS relations (
    id TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    type TEXT NOT NULL,
    object TEXT NOT NULL,
    provenance TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    ended_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS relations_by_subject ON relations (subject);
CREATE INDEX IF NOT EXISTS relations_by_object ON relations (object);
CREATE TABLE IF NOT EXISTS assertions (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    object TEXT NOT NULL,
    by_whom TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    withdrawn_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_links (
    id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL,
    system_id TEXT NOT NULL,
    role TEXT NOT NULL,
    by_whom TEXT NOT NULL,
    created_at TEXT NOT NULL,
    removed_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_links_by_system ON memory_links (system_id);
CREATE TABLE IF NOT EXISTS source_pending (
    observation_id TEXT NOT NULL,
    field TEXT NOT NULL,
    revision TEXT NOT NULL,
    value TEXT NOT NULL,
    poll INTEGER NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (observation_id, field)
);
CREATE TABLE IF NOT EXISTS record_notes (
    record_id TEXT PRIMARY KEY,
    headline TEXT NOT NULL,
    system_id TEXT,
    facet TEXT NOT NULL,
    written_by TEXT NOT NULL,
    written_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS record_notes_by_system ON record_notes (system_id);
CREATE TABLE IF NOT EXISTS question_stages (
    question_id TEXT PRIMARY KEY,
    stage TEXT NOT NULL,
    plain TEXT,
    labels TEXT NOT NULL DEFAULT '{}',
    reason TEXT,
    findings TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_tasks (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    question_id TEXT,
    system_id TEXT,
    project_id TEXT,
    facet TEXT,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL,
    offered INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_tasks_by_status ON agent_tasks (status, kind);
CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5 (
    text, subjects, tags,
    content = 'records',
    content_rowid = 'seq',
    tokenize = 'unicode61 remove_diacritics 2',
    prefix = '2 3'
);
CREATE TRIGGER IF NOT EXISTS records_fts_insert AFTER INSERT ON records BEGIN
    INSERT INTO records_fts (rowid, text, subjects, tags)
    VALUES (new.seq, new.text, new.subjects, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS records_fts_delete AFTER DELETE ON records BEGIN
    INSERT INTO records_fts (records_fts, rowid, text, subjects, tags)
    VALUES ('delete', old.seq, old.text, old.subjects, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS records_fts_update AFTER UPDATE OF text, subjects, tags ON records BEGIN
    INSERT INTO records_fts (records_fts, rowid, text, subjects, tags)
    VALUES ('delete', old.seq, old.text, old.subjects, old.tags);
    INSERT INTO records_fts (rowid, text, subjects, tags)
    VALUES (new.seq, new.text, new.subjects, new.tags);
END;
CREATE TABLE IF NOT EXISTS changes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    tbl TEXT NOT NULL,
    key TEXT NOT NULL,
    op TEXT NOT NULL CHECK (op IN ('upsert', 'delete')),
    by_connection TEXT,
    at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX IF NOT EXISTS changes_by_key ON changes (tbl, key, seq);
CREATE TABLE IF NOT EXISTS sync_seen (
    tbl TEXT NOT NULL,
    key TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY (tbl, key)
);
CREATE TABLE IF NOT EXISTS turn_writes (
    seq INTEGER PRIMARY KEY,
    turn TEXT NOT NULL,
    tbl TEXT NOT NULL,
    key TEXT NOT NULL,
    outcome TEXT CHECK (outcome IN ('accepted', 'overridden', 'refused')),
    material TEXT
);
CREATE TABLE IF NOT EXISTS change_after (
    tbl TEXT NOT NULL,
    key TEXT NOT NULL,
    seq INTEGER NOT NULL,
    dep_tbl TEXT NOT NULL,
    dep_key TEXT NOT NULL,
    dep_seq INTEGER NOT NULL,
    dep_material TEXT,
    kind TEXT NOT NULL DEFAULT 'exact' CHECK (kind IN ('exact', 'replacement')),
    PRIMARY KEY (tbl, key, seq, dep_tbl, dep_key)
);
CREATE TABLE IF NOT EXISTS change_settled (
    tbl TEXT NOT NULL,
    key TEXT NOT NULL,
    through INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('accepted', 'overridden', 'refused')),
    material TEXT,
    at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (tbl, key, through)
);
CREATE TABLE IF NOT EXISTS retired_into (
    key TEXT PRIMARY KEY,
    successor TEXT NOT NULL,
    content TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_replay (
    tbl TEXT NOT NULL,
    key TEXT NOT NULL,
    lineage TEXT NOT NULL,
    PRIMARY KEY (tbl, key)
);
"""


@dataclass(frozen=True)
class SyncedTable:
    """A table a KnowItAll2 server shares between computers.

    ``columns`` is what travels (the table's own ``seq`` never does); a change
    to any of ``tracked`` counts as a change worth sharing. ``stamp`` names the
    columns that say which of two versions is newer (the first one set counts).

    Free text is screened for secrets wherever it is written (review
    2026-10-24, R4): ``content`` is what a memory says, refused when it holds
    one; ``prose`` is what was said about it (reasons, findings, summaries),
    kept with the secret redacted, so that retiring a memory saved before the
    screening knew a shape is never blocked. ``parents`` names the shared rows
    a row belongs to, (column, parent table), whether or not SQLite enforces
    the link (review 2026-10-24, F-14): a row waits for its parents on both
    sides of a sync.
    """

    name: str
    key: str
    columns: tuple[str, ...]
    tracked: tuple[str, ...]
    stamp: tuple[str, ...]
    json_columns: tuple[str, ...] = ()
    deletable: bool = False
    content: tuple[str, ...] = ()
    prose: tuple[str, ...] = ()
    parents: tuple[tuple[str, str], ...] = ()


def _names(text: str) -> tuple[str, ...]:
    return tuple(column.strip() for column in text.split(",") if column.strip())


def _synced(name: str, key: str, columns: str, *, quiet: str = "", stamp: str, json_columns: str = "",
            deletable: bool = False, content: str = "", prose: str = "", parents: str = "") -> SyncedTable:
    names = _names(columns)
    silent = set(_names(quiet))
    return SyncedTable(
        name, key, names, tuple(column for column in names if column not in silent and column != key),
        _names(stamp), _names(json_columns), deletable, _names(content), _names(prose),
        tuple(tuple(link.split(">")) for link in _names(parents)),  # type: ignore[misc]
    )


# Parents before children, so a computer's whole memory is noted, and sent, in this order when it connects.
SYNCED_TABLES: dict[str, SyncedTable] = {table.name: table for table in (
    _synced("projects", "id", "id, name, remote, created_at, last_seen_at", quiet="created_at, last_seen_at",
            stamp="last_seen_at"),
    _synced("systems", "id", "id, name, area, kind, aliases, summary, gaps, profiled, created_at, updated_at, "
            "asset, asset_from",
            stamp="updated_at", json_columns="aliases, gaps", prose="name, aliases, summary, gaps, asset"),
    _synced("records", "id", "id, kind, text, subjects, tags, scope, project_id, status, verification, "
            "source_kind, source_agent, source_session, content_hash, created_at, updated_at, confirmed_at, "
            "superseded_by, retired_reason, recall_count, last_used_at, source_computer",
            quiet="recall_count, last_used_at",
            stamp="updated_at", json_columns="subjects, tags", content="text, subjects, tags",
            prose="retired_reason", parents="project_id>projects"),
    # What a linked source reports about one of its devices (``sources``); the time it was last seen is local.
    _synced("observations", "id", "id, source, origin, name, system_id, data, changed_at, seen_at, gone_at",
            quiet="seen_at", stamp="changed_at", prose="name, data", parents="system_id>systems"),
    # Identity (docs/source-identity-design.md): written by the server that polls the links, except assertions and
    # memory links, which any computer writes.
    _synced("source_links", "id", "id, label, kind, scope, interval_minutes, revision, reviewed, poll, complete_at, coverage, coverage_digest, "
            "failing, error, updated_at", stamp="updated_at", prose="label, error, coverage, failing"),
    _synced("source_bindings", "id", "id, link_id, record_set, native_key, generation, revision, observation_id, system_id, "
            "decision, reason, first_seen_at, inactive_at, updated_at", stamp="updated_at",
            prose="reason", parents="observation_id>observations, system_id>systems"),
    _synced("identifiers", "id", "id, binding_id, type, value, carried, part, first_seen_at, suspended_at, gone_at, "
            "updated_at",
            stamp="updated_at", parents="binding_id>source_bindings"),
    _synced("relations", "id", "id, subject, type, object, provenance, first_seen_at, ended_at, updated_at",
            stamp="updated_at"),
    _synced("assertions", "id", "id, kind, subject, object, by_whom, reason, evidence, created_at, withdrawn_at, "
            "updated_at", stamp="updated_at", json_columns="evidence", prose="reason, evidence"),
    _synced("memory_links", "id", "id, record_id, system_id, role, by_whom, created_at, removed_at, updated_at",
            stamp="updated_at", parents="record_id>records, system_id>systems"),
    _synced("record_notes", "record_id", "record_id, headline, system_id, facet, written_by, written_at",
            stamp="written_at", prose="headline", parents="record_id>records, system_id>systems"),
    _synced("questions", "id", "id, kind, prompt, record_ids, options, status, created_at, answered_at, answer",
            stamp="answered_at, created_at", json_columns="record_ids, options", prose="prompt, options, answer"),
    _synced("question_stages", "question_id", "question_id, stage, plain, labels, reason, findings, updated_at",
            stamp="updated_at", json_columns="labels, findings", prose="plain, labels, reason, findings",
            parents="question_id>questions"),
    _synced("agent_tasks", "id", "id, kind, question_id, system_id, project_id, facet, prompt, status, offered, "
            "result, created_at, updated_at", stamp="updated_at", prose="prompt, result",
            parents="question_id>questions, system_id>systems, project_id>projects"),
    _synced("reviews", "fingerprint", "fingerprint, scope_key, reviewed_at, outcome, failures",
            stamp="reviewed_at", deletable=True),
)}


# What stands where a memory's words were, after the user deleted a chat with what was learned from it.
ERASED_TEXT = "(deleted at the user's request)"
ERASED_REASON = "deleted at the user's request"
_CLEARED = "erased.cleared"   # the memories whose words the journal has already lost, as each was erased


class SecretRefused(ValueError):
    """Memory content that holds a secret: refused where it is written, as ``remember`` refuses it."""


def refuse_secrets(*texts: str | None) -> None:
    """Raise :class:`SecretRefused` when any of these, read together, holds a secret."""

    findings = find_secrets("\n".join(text for text in texts if text))
    if findings:
        kinds = ", ".join(sorted({finding.kind for finding in findings}))
        raise SecretRefused(f"Not saved: this looks like it contains a secret ({kinds}). KnowItAll2 never stores "
                            "secrets; save where the credential is kept instead.")


def scrub(value: Any) -> Any:
    """Diagnostic prose with every secret in it redacted: text, or lists and dicts of it, string by string."""

    if isinstance(value, str):
        return redact(value) if find_secrets(value) else value
    if isinstance(value, (list, tuple)):
        return [scrub(item) for item in value]
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    return value

# Change tracking is off unless the database says so: a server always tracks,
# a computer connected to one tracks its own changes to send. While a
# computer applies changes that came from the server, it does not track them.
TRACK_KEY = "changes.track"
APPLYING_KEY = "changes.applying"
BY_KEY = "changes.by"


def _change_triggers() -> str:
    when = (f"EXISTS (SELECT 1 FROM meta WHERE key = '{TRACK_KEY}') "
            f"AND NOT EXISTS (SELECT 1 FROM meta WHERE key = '{APPLYING_KEY}')")
    by = f"(SELECT value FROM meta WHERE key = '{BY_KEY}')"
    statements = []
    for table in SYNCED_TABLES.values():
        changed = " OR ".join(f"old.{column} IS NOT new.{column}" for column in table.tracked)
        for event, row, op, condition in (
            ("INSERT", "new", "upsert", when),
            ("UPDATE", "new", "upsert", f"{when} AND ({changed})"),
            ("DELETE", "old", "delete", when),
        ):
            statements.append(
                f"CREATE TRIGGER IF NOT EXISTS changes_{table.name}_{event.lower()} AFTER {event} ON {table.name} "
                f"WHEN {condition} BEGIN INSERT INTO changes (tbl, key, op, by_connection) "
                f"VALUES ('{table.name}', {row}.{table.key}, '{op}', {by}); END;"
            )
    return "\n".join(statements)


# What the knowledge files show (``known.render``): every change to one of these columns counts in
# KNOWN_GENERATION, so the files' change marker sees it, even a change from the server that carries an
# older time than the newest one here. Use counts are left out: a recall changes nothing shown. These are
# created if missing and never rebuilt, so a changed definition needs new trigger names.
KNOWN_GENERATION = "known.generation"
_SHOWN_COLUMNS = {
    "records": "id, kind, text, scope, project_id, status, verification, created_at",
    "record_notes": "record_id, system_id, facet",
    "systems": "id, name, aliases",
    "projects": "id, name",
    "project_paths": "project_id, path",
}


def _known_triggers() -> str:
    count = (f"INSERT INTO meta (key, value) VALUES ('{KNOWN_GENERATION}', '1') "
             "ON CONFLICT (key) DO UPDATE SET value = CAST(value AS INTEGER) + 1")
    statements = []
    for table, columns in _SHOWN_COLUMNS.items():
        changed = " OR ".join(f"old.{column} IS NOT new.{column}" for column in columns.split(", "))
        for event, condition in (("INSERT", ""), ("DELETE", ""), ("UPDATE", f" WHEN {changed}")):
            statements.append(f"CREATE TRIGGER IF NOT EXISTS known_{table}_{event.lower()} AFTER {event} ON {table}"
                              f"{condition} BEGIN {count}; END;")
    return "\n".join(statements)


_KNOWN_TRIGGERS = _known_triggers()

# Triggers of this computer's own sync bookkeeping (review findings F5, F8), kept apart from the schema script so a
# store made by an earlier build of them gets the current ones (``Store._ensure_local_sync``).
_LOCAL_SYNC_TRIGGERS = {
    "retired_into_noted": """CREATE TRIGGER IF NOT EXISTS retired_into_noted AFTER UPDATE OF superseded_by ON records
WHEN NEW.status = 'superseded' AND NEW.superseded_by IS NOT NULL AND NEW.superseded_by IS NOT OLD.superseded_by
     AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'server.epoch') BEGIN
    INSERT OR REPLACE INTO retired_into (key, successor, content)
    SELECT NEW.id, NEW.superseded_by, json_array(b.text, b.kind, b.scope, b.project_id)
    FROM records b WHERE b.id = NEW.superseded_by;
END;""",
    "change_after_replacement": """CREATE TRIGGER IF NOT EXISTS change_after_replacement AFTER INSERT ON changes
WHEN NEW.tbl = 'records' AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'server.epoch') BEGIN
    INSERT OR IGNORE INTO change_after (tbl, key, seq, dep_tbl, dep_key, dep_seq, dep_material, kind)
    SELECT 'records', NEW.key, NEW.seq, 'records', r.superseded_by,
           (SELECT MAX(c.seq) FROM changes c WHERE c.tbl = 'records' AND c.key = r.superseded_by),
           (SELECT json_array(b.status, b.superseded_by, b.retired_reason, b.text, b.kind, b.verification, b.scope,
                              b.project_id) FROM records b WHERE b.id = r.superseded_by), 'replacement'
    FROM records r
    WHERE r.id = NEW.key AND r.status = 'superseded' AND r.superseded_by IS NOT NULL
      AND EXISTS (SELECT 1 FROM changes c WHERE c.tbl = 'records' AND c.key = r.superseded_by);
END;""",
}
# Columns added to those tables after they first appeared, for the same stores.
_LOCAL_SYNC_COLUMNS = {
    "turn_writes": {"material": "TEXT"},
    "change_after": {"dep_material": "TEXT",
                     "kind": "TEXT NOT NULL DEFAULT 'exact' CHECK (kind IN ('exact', 'replacement'))",
                     "met": "INTEGER NOT NULL DEFAULT 0"},
    "change_settled": {"material": "TEXT"},
    # The server's versions of the row this computer's copy is built on, newest first, each [number, token]
    # (F-11): after the server's history is put back, it finds the newest one it still has.
    "sync_seen": {"lineage": "TEXT"},
}


# Rule: any change to these triggers (a synced table, or its columns or quiet columns, added, removed or
# changed) bumps SCHEMA_VERSION with a migration, even an empty one. Each process rebuilds the triggers when
# their hash differs from the one in the database, so without the bump an older process (a learner or an app
# still running across an update) would put its own triggers back, and the two versions would replace each
# other's triggers back and forth; the bump makes the older process refuse the newer database instead.
_CHANGE_TRIGGERS = _change_triggers()
_TRIGGERS_VERSION = hashlib.sha256(_CHANGE_TRIGGERS.encode("utf-8")).hexdigest()[:16]
TRIGGERS_KEY = "changes.triggers"


def computer_name() -> str | None:
    """This computer's name, kept with each memory it saves, so a shared memory says where it came from."""

    name = platform.node().strip()
    return name[:80] or None

# Store.candidate_origin's answers: (database, memory) -> (when, (agent, project) or None for "none found").
_ORIGINS: dict[tuple[str, str], tuple[float, tuple[str | None, str | None] | None]] = {}
_ORIGINS_KEPT = 50_000
_ORIGIN_SECONDS = 1800
_NO_ORIGIN_SECONDS = 300

_COLUMNS = (
    "r.id, r.kind, r.text, r.subjects, r.tags, r.scope, r.project_id, p.name AS project_name, "
    "r.status, r.verification, r.source_kind, r.source_agent, r.source_session, "
    "r.created_at, r.updated_at, r.confirmed_at, r.superseded_by, r.retired_reason, r.source_computer, "
    "(SELECT value FROM meta WHERE key = 'correction.revision.' || r.id) AS write_revision"
)
_FROM = "FROM records r LEFT JOIN projects p ON p.id = r.project_id"
# Let FTS5 find matches once, then look up each record by rowid. With an ordinary JOIN,
# SQLite can probe FTS5 once per active record per keyword, even after ANALYZE when
# a large project shares the index with many small ones.
_FROM_MATCHES = "FROM records_fts CROSS JOIN records r ON r.seq = records_fts.rowid"


_WAL_ATTEMPTS = 10
_CREATE_ATTEMPTS = 10


def _busy(exc: sqlite3.Error) -> bool:
    """Whether SQLite gave up because another connection held the lock it needed."""

    return getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY


def _schema_moved(exc: sqlite3.Error) -> bool:
    """Whether SQLite gave up because other connections kept changing the tables while it read them."""

    return getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_SCHEMA


class StoreError(RuntimeError):
    """The local memory store could not be opened or used.

    ``reason`` says why, so the fix offered can fit: ``newer_schema`` (a newer
    KnowItAll2 upgraded it), ``no_fts5`` (this Python's SQLite lacks full-text
    search), ``busy`` (another process held it too long), ``unreadable`` (not
    a database, or damaged), ``older_schema`` (opened only to read, it needs
    an upgrade first), or ``io`` (it could not be opened, read or written:
    permissions, disk space, or the path).
    """

    def __init__(self, message: str, *, reason: str = "io") -> None:
        super().__init__(message)
        self.reason = reason


def error_reason(exc: sqlite3.Error) -> str:
    """The :class:`StoreError` reason for an SQLite failure."""

    if "fts5" in str(exc).lower():
        return "no_fts5"
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return "busy"
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return "unreadable"
    return "io"


def _newer_schema(version: object) -> StoreError:
    # Most often a long-running agent session whose server started before an
    # update; the memories are fine, and a new session loads the new version.
    return StoreError(
        f"the memory store was upgraded to schema {version} by a newer KnowItAll2 than this process "
        f"(schema {SCHEMA_VERSION}). If KnowItAll2 was updated while this session was running, restart the "
        "session or the agent app to load the new version; the memories are safe. Otherwise, update "
        "KnowItAll2 (see docs/install-for-agents.md)",
        reason="newer_schema",
    )


# A journal entry of a learning run whose maintenance made a model call, or of a manual maintenance run that did.
_MAINTENANCE_CALLED = (
    "json_valid(details) AND ((kind = 'learning' AND CAST(json_extract(details, '$.maintenance.calls') AS INTEGER) > 0)"
    " OR (kind = 'maintenance' AND CAST(json_extract(details, '$.calls') AS INTEGER) > 0))"
)


def _maintenance_queue(part: dict) -> dict | None:
    queue = part.get("queue")
    if not isinstance(queue, dict):
        return None
    for name in ("fresh_groups", "periodic_groups", "waiting_groups", "gave_up_groups", "completed_groups"):
        if type(queue.get(name)) is not int or queue[name] < 0:
            return None
    versions = ("fresh_versions", "periodic_versions", "waiting_versions", "gave_up_versions",
                "completed_versions", "held_versions")
    if any(name in queue for name in versions) and any(
            type(queue.get(name)) is not int or queue[name] < 0 for name in versions):
        return None
    for name in ("requested_versions", "alone_versions", "missing_evidence_versions", "actionable_priority_versions",
                 "unreviewed_versions", "unresolved_corrections", "expiring_versions", "expiring_unreviewed_versions",
                 "ready_versions", "first_completed", "requested_completed"):
        if name in queue and (type(queue[name]) is not int or queue[name] < 0):
            return None
    interval = queue.get("sample_interval_days")
    if interval is not None and (type(interval) is not int or interval <= 0):
        return None
    return queue


def maintenance_pressure(connection: sqlite3.Connection, now: datetime, *,
                         latest: tuple[int, int, int] | None = None) -> dict[str, Any]:
    """Summarize the local journal's comparable week of queue observations and charges."""
    from .learning.state import MAINTENANCE_RESERVE, OBSERVATION_ONLY

    cutoff = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = connection.execute(
        "SELECT at, CASE WHEN kind='learning' THEN json_extract(details, '$.maintenance') ELSE details END "
        "FROM events WHERE at BETWEEN ? AND ? AND json_valid(details) AND (kind='maintenance' OR "
        "(kind='learning' AND json_type(details, '$.maintenance')='object')) "
        "ORDER BY at, seq", (cutoff, now.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    counts = {"normal": 0, "reserve": 0, "manual": 0, "observed": 0, "normal_completed": 0, "reserve_completed": 0,
              "manual_completed": 0, "observed_completed": 0, "expired": 0, "intake": 0, "observations": 0}
    # A queue count made without the lease still adds its intake and expiries, never a daily trend sample.
    buckets = {"maintenance": "normal", MAINTENANCE_RESERVE: "reserve", "user": "manual", OBSERVATION_ONLY: "observed"}
    daily = {}
    for at, raw in rows:
        part = json.loads(raw) if raw is not None else None
        queue = _maintenance_queue(part) if isinstance(part, dict) else None
        origin = part.get("origin") if isinstance(part, dict) else None
        if not queue or "ready_versions" not in queue or not isinstance(origin, str) or origin not in buckets:
            continue
        bucket = buckets[origin]
        calls = part.get("calls")
        if type(calls) is int and calls >= 0:
            counts[bucket] += calls
        counts[f"{bucket}_completed"] += queue.get("first_completed", 0) + queue.get("requested_completed", 0)
        expired = part.get("statuses_expired")
        if type(expired) is int and expired >= 0:
            counts["expired"] += expired
        intake, since = part.get("observed_intake"), part.get("observed_since")
        if type(intake) is int and intake >= 0 and isinstance(since, str) and cutoff <= since <= at:
            counts["intake"] += intake
            counts["observations"] += 1
        if (bucket == "normal" and type(part.get("budget_left")) is int
                and "actionable_priority_versions" in queue):
            daily[at[:10]] = (queue["ready_versions"], part["budget_left"], queue["actionable_priority_versions"])
    if latest is not None:  # the lease holder's sample from the run being published, newest of today
        daily[now.strftime("%Y-%m-%d")] = latest
    days = [(now - timedelta(days=offset)).strftime("%Y-%m-%d") for offset in (2, 1, 0)]
    recent = [daily.get(day) for day in days]
    # Growth at the cap is judged only from three consecutive daily samples; a gap leaves it unknown.
    counts["trend_known"] = all(day is not None for day in recent)
    counts["growing_at_cap"] = (all(day is not None and day[0] > 0 and day[1] == 0 for day in recent)
                                and recent[0][2] < recent[-1][2])
    counts["normal_days"] = len(daily)
    return counts


def maintenance_record(connection: sqlite3.Connection) -> dict[str, Any]:
    """Read the most recent maintenance result and comparable week-old debt from the journal."""

    last_call = connection.execute(f"SELECT MAX(at) FROM events WHERE {_MAINTENANCE_CALLED}").fetchone()[0]
    newest = connection.execute(
        "SELECT at, CASE WHEN kind = 'learning' THEN json_extract(details, '$.maintenance') ELSE details END "
        "FROM events WHERE json_valid(details) AND ((kind = 'learning' "
        "AND json_type(details, '$.maintenance') = 'object') OR kind = 'maintenance') ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    waiting = 0
    queue = earlier = None
    if newest is not None:
        at, raw = newest
        part = json.loads(raw)
        groups = part.get("groups") if isinstance(part, dict) else None
        count = groups.get("review") if isinstance(groups, dict) else None
        waiting = count if type(count) is int else 0
        queue = _maintenance_queue(part) if isinstance(part, dict) else None
        if queue is not None:
            try:
                measured = datetime.fromisoformat(at)
            except ValueError:
                queue = None
            else:
                bounds = tuple((measured - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
                               for days in (8, 6))
                rows = connection.execute(
                    "SELECT at, CASE WHEN kind = 'learning' THEN json_extract(details, '$.maintenance') "
                    "ELSE details END FROM events WHERE at BETWEEN ? AND ? AND json_valid(details) "
                    "AND ((kind = 'learning' AND json_type(details, '$.maintenance.queue') = 'object') "
                    "OR (kind = 'maintenance' AND json_type(details, '$.queue') = 'object')) "
                    "ORDER BY at DESC, seq DESC LIMIT 20", bounds
                )
                for old_at, raw in rows:
                    history = _maintenance_queue(json.loads(raw))
                    units = "versions" if "fresh_versions" in queue else "groups"
                    fresh = "unreviewed_versions" if "unreviewed_versions" in queue else f"fresh_{units}"
                    periodic = f"periodic_{units}"
                    if history is not None and fresh in history and (
                            ("fresh_versions" in history) == ("fresh_versions" in queue)) and (
                            history.get("sample_interval_days") == queue.get("sample_interval_days")):
                        earlier = {"at": old_at, fresh: history[fresh], periodic: history[periodic]}
                        break
    first_run = connection.execute("SELECT MIN(at) FROM events WHERE kind = 'learning'").fetchone()[0]
    return {"last_call": last_call, "waiting": waiting, "first_run": first_run, "queue": queue,
            "queue_at": newest[0] if queue is not None else None, "earlier_queue": earlier}


def inspect_maintenance(path: Path) -> dict[str, Any]:
    """``maintenance_record`` of a database file, opened read-only, for ``doctor``."""

    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise StoreError(f"cannot open the memory store at {path}: {exc}", reason=error_reason(exc)) from exc
    try:
        return maintenance_record(connection)
    except sqlite3.Error as exc:
        raise StoreError(f"the journal cannot be read: {exc}", reason=error_reason(exc)) from exc
    finally:
        connection.close()


def inspect_database(path: Path) -> dict[str, Any]:
    """Look at a database file without changing it, for ``doctor``.

    The file is opened read-only: nothing is migrated, rebuilt or written.
    Returns its schema version (None for an empty file, which is set up on
    first use), its active memory count, and each active memory's id with
    the text screened for secrets, after SQLite's quick integrity check;
    raises :class:`StoreError` with a reason when it cannot be used.
    """

    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise StoreError(f"cannot open the memory store at {path}: {exc}", reason=error_reason(exc)) from exc
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not tables:
            return {"schema_version": None, "active": 0, "memories": []}
        if "meta" not in tables or "records" not in tables:
            raise StoreError(f"{path} is not a KnowItAll2 memory store", reason="unreadable")
        row = connection.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        version = int(row[0]) if row is not None and str(row[0]).isdigit() else None
        if version is not None and version > SCHEMA_VERSION:
            raise _newer_schema(version)
        problems = [str(found[0]) for found in connection.execute("PRAGMA quick_check").fetchall()]
        if problems != ["ok"]:
            raise StoreError(f"the memory store is damaged: {problems[0]}", reason="unreadable")
        memories = []
        for record_id, text, subjects, tags in connection.execute(
            "SELECT id, text, subjects, tags FROM records WHERE status = 'active'"
        ):
            # The text ``remember`` screens for secrets: the memory and its subjects and tags.
            memories.append((record_id, "\n".join([text, *json.loads(subjects), *json.loads(tags)])))
    except sqlite3.Error as exc:
        raise StoreError(f"the memory store cannot be read: {exc}", reason=error_reason(exc)) from exc
    except ValueError as exc:
        raise StoreError(f"the memory store is damaged: {exc}", reason="unreadable") from exc
    finally:
        connection.close()
    return {"schema_version": version, "active": len(memories), "memories": memories}


@dataclass(frozen=True)
class RecordRow:
    id: str
    kind: str
    text: str
    subjects: tuple[str, ...]
    tags: tuple[str, ...]
    scope: str
    project_id: str | None
    project_name: str | None
    status: str
    verification: str
    source_kind: str
    source_agent: str | None
    source_session: str | None
    created_at: str
    updated_at: str
    confirmed_at: str | None
    superseded_by: str | None
    retired_reason: str | None = None
    source_computer: str | None = None
    write_revision: str | None = field(default=None, compare=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """The record as exposed by the app. The local correction revision is an internal field."""
        fields = vars(self).copy()
        del fields["write_revision"]
        return fields

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "RecordRow":
        return cls(
            id=row["id"],
            kind=row["kind"],
            text=row["text"],
            subjects=tuple(json.loads(row["subjects"])),
            tags=tuple(json.loads(row["tags"])),
            scope=row["scope"],
            project_id=row["project_id"],
            project_name=row["project_name"],
            status=row["status"],
            verification=row["verification"],
            source_kind=row["source_kind"],
            source_agent=row["source_agent"],
            source_session=row["source_session"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            confirmed_at=row["confirmed_at"],
            superseded_by=row["superseded_by"],
            retired_reason=row["retired_reason"],
            source_computer=row["source_computer"],
            write_revision=row["write_revision"],
        )


class Store:
    """All reads and writes of the memory database.

    Multi-step writes run inside :meth:`transaction`; single statements are
    atomic on their own. Several agent processes may share one database file.
    """

    def __init__(self, connection: sqlite3.Connection, path: Path | None) -> None:
        self._connection = connection
        self._connection.row_factory = sqlite3.Row
        self.path = path

    @classmethod
    def open(cls, path: Path, *, timeout: float = 5.0) -> "Store":
        """The store, created or upgraded as needed; ``timeout`` is how long a write waits for another process."""

        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(str(path), timeout=timeout, isolation_level=None)
        except (OSError, sqlite3.Error) as exc:
            reason = error_reason(exc) if isinstance(exc, sqlite3.Error) else "io"
            raise StoreError(f"cannot open the memory store at {path}: {exc}", reason=reason) from exc
        store = cls(connection, path)
        try:
            store._initialize(file_backed=True, timeout=timeout)
        except BaseException:
            connection.close()
            raise
        return store

    @classmethod
    def open_read_only(cls, path: Path, *, timeout: float = 1.0) -> "Store":
        """The store opened only to read: nothing is created, upgraded or written, so another process holding
        the write lock does not hold it up. Raises :class:`StoreError` when the store is missing or needs the
        upgrade :meth:`open` makes."""

        if not path.is_file():
            raise StoreError(f"there is no memory store at {path} yet")
        try:
            connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout,
                                         isolation_level=None)
        except sqlite3.Error as exc:
            raise StoreError(f"cannot open the memory store at {path}: {exc}", reason=error_reason(exc)) from exc
        store = cls(connection, path)
        try:
            row = connection.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            version = int(row["value"]) if row is not None else None
            if version is not None and version > SCHEMA_VERSION:
                raise _newer_schema(version)
            if version != SCHEMA_VERSION:
                raise StoreError(f"the memory store at {path} needs an upgrade first", reason="older_schema")
        except sqlite3.Error as exc:
            connection.close()
            raise StoreError(f"cannot read the memory store at {path}: {exc}", reason=error_reason(exc)) from exc
        except BaseException:
            connection.close()
            raise
        return store

    @classmethod
    def in_memory(cls) -> "Store":
        store = cls(sqlite3.connect(":memory:", isolation_level=None), None)
        store._initialize(file_backed=False)
        return store

    def close(self) -> None:
        self._connection.close()

    @property
    def connection(self) -> sqlite3.Connection:
        """The raw connection, for the sharing layer (``sync``) that works on whole rows."""

        return self._connection

    def _initialize(self, *, file_backed: bool, timeout: float = 5.0) -> None:
        read_version = "SELECT value FROM meta WHERE key = 'schema_version'"
        try:
            self._connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
            self._connection.execute("PRAGMA foreign_keys = ON")
            if file_backed:
                self._use_wal()
            self._create_tables()
            row = self._connection.execute(read_version).fetchone()
            if row is None:
                # Several processes may create a new database together; the first to write the version wins.
                self._connection.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
                )
                row = self._connection.execute(read_version).fetchone()
        except sqlite3.OperationalError as exc:
            if "fts5" in str(exc).lower():
                raise StoreError(
                    "this Python's SQLite lacks FTS5 full-text search, which KnowItAll2 requires", reason="no_fts5"
                ) from exc
            raise StoreError(f"cannot initialize the memory store: {exc}", reason=error_reason(exc)) from exc
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"the memory store is unreadable: {exc}", reason="unreadable") from exc
        if int(row["value"]) > SCHEMA_VERSION:
            raise _newer_schema(row["value"])
        elif int(row["value"]) < SCHEMA_VERSION:
            self._migrate()
        self._ensure_change_triggers()

    def _create_tables(self) -> None:
        """Create whatever tables and triggers the database lacks.

        SQLite re-reads the schema when another connection changes it, but only
        so many times for one statement; when several processes create a new
        database together, one of them can run out. Every step here looks at
        what is already there, so starting over is safe.
        """

        for attempt in range(1, _CREATE_ATTEMPTS + 1):
            try:
                self._connection.executescript(_SCHEMA + _KNOWN_TRIGGERS)
                self._ensure_local_sync()
                return
            except sqlite3.OperationalError as exc:
                if not _schema_moved(exc) or attempt == _CREATE_ATTEMPTS:
                    raise
            time.sleep(0.05 * attempt)

    def _ensure_local_sync(self) -> None:
        """Give a store this computer's current sync bookkeeping: the columns its tables gained, and its triggers
        as they are now (a store made by an earlier build kept the old ones, which CREATE ... IF NOT EXISTS leaves
        in place). Only what differs is changed, in one transaction."""

        connection = self._connection
        missing = [(table, column, kind) for table, columns in _LOCAL_SYNC_COLUMNS.items()
                   for column, kind in columns.items()
                   if column not in {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}]
        stored = dict(connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND name IN (%s)"
            % ",".join("?" * len(_LOCAL_SYNC_TRIGGERS)), list(_LOCAL_SYNC_TRIGGERS)).fetchall())
        # SQLite keeps a trigger's statement without "IF NOT EXISTS" and its final semicolon.
        stale = [name for name, sql in _LOCAL_SYNC_TRIGGERS.items()
                 if " ".join(str(stored.get(name) or "").split())
                 != " ".join(sql.split()).replace("CREATE TRIGGER IF NOT EXISTS", "CREATE TRIGGER", 1).rstrip(";")]
        if not missing and not stale:
            return
        connection.execute("BEGIN IMMEDIATE")
        try:
            for table, column, kind in missing:
                if column not in {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
                    if (table, column) == ("change_after", "kind"):
                        # Edges made before kinds existed: those from a memory to the one that replaces it came from
                        # the replacement trigger (or its retry), and wait for the replacement's words only.
                        connection.execute(
                            "UPDATE change_after SET kind = 'replacement' WHERE tbl = 'records' AND dep_tbl = 'records' "
                            "AND EXISTS (SELECT 1 FROM records r WHERE r.id = change_after.key "
                            "AND r.superseded_by = change_after.dep_key)")
            for name in stale:
                connection.execute(f"DROP TRIGGER IF EXISTS {name}")
                connection.execute(_LOCAL_SYNC_TRIGGERS[name])
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise

    def _use_wal(self) -> None:
        """Switch the database to write-ahead logging, unless it already is.

        Switching needs the file to itself, and SQLite reports "locked" at once
        instead of waiting; when several processes create a new database
        together, the ones that lose wait a moment and look again.
        """

        for attempt in range(1, _WAL_ATTEMPTS + 1):
            try:
                if str(self._connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
                    return
                self._connection.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if not _busy(exc) or attempt == _WAL_ATTEMPTS:
                    raise
            time.sleep(0.05 * attempt)

    def _ensure_change_triggers(self) -> None:
        """Create the change triggers, or rebuild them when their definition changed (such as a new column)."""

        if self.get_meta(TRIGGERS_KEY) == _TRIGGERS_VERSION:
            return
        try:
            with self.transaction():
                if self.get_meta(TRIGGERS_KEY) == _TRIGGERS_VERSION:
                    return
                for (name,) in self._connection.execute(
                    r"SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'changes\_%' ESCAPE '\'",
                ).fetchall():
                    self._connection.execute(f"DROP TRIGGER {name}")
                for statement in _CHANGE_TRIGGERS.splitlines():
                    self._connection.execute(statement)
                self.set_meta(TRIGGERS_KEY, _TRIGGERS_VERSION)
        except sqlite3.Error as exc:
            raise StoreError(f"cannot prepare the memory store for sharing: {exc}", reason=error_reason(exc)) from exc

    def _migrate(self) -> None:
        """Bring an older database up to date, once, even if several processes open it together.

        A file-backed database is first copied beside itself with SQLite's
        backup API, so the upgrade can always be undone.
        """

        try:
            if self.path is not None:
                version = int(self._connection.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0])
                if version < SCHEMA_VERSION:
                    self._keep_before_upgrade(version)
            with self.transaction():
                version = int(self._connection.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'",
                ).fetchone()["value"])
                for target in range(version + 1, SCHEMA_VERSION + 1):
                    for statement in _MIGRATIONS.get(target, ()):
                        # A table this database did not have yet was just created with every current column.
                        added = re.fullmatch(r"ALTER TABLE (\w+) ADD COLUMN (\w+) .*", statement)
                        if added and added.group(2) in {row[1] for row in self._connection.execute(
                                f"PRAGMA table_info({added.group(1)})")}:
                            continue
                        self._connection.execute(statement)
                self._connection.execute(
                    "UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION),),
                )
        except sqlite3.Error as exc:
            raise StoreError(f"cannot upgrade the memory store: {exc}", reason=error_reason(exc)) from exc

    def _keep_before_upgrade(self, version: int) -> None:
        """Copy the database beside itself as ``<name>.schema<version>-backup``, so the upgrade can be undone.

        Several processes may open an older database together, and one may finish upgrading while another
        copies: the copy is made under its own name and kept only if it still holds ``version``, and a backup
        of that version already kept is never replaced.
        """

        assert self.path is not None
        backup_path = self.path.with_name(f"{self.path.stem}.schema{version}-backup{self.path.suffix}")
        if backup_path.exists():
            # An earlier attempt kept one, and the older version may have written since: a fresh copy is kept
            # beside it, never over it.
            stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
            backup_path = backup_path.with_name(f"{self.path.stem}.schema{version}-backup-{stamp}{self.path.suffix}")
            if backup_path.exists():
                return
        temporary = backup_path.with_name(f"{backup_path.name}.{os.getpid()}-{time.monotonic_ns()}.tmp")
        try:
            target = sqlite3.connect(str(temporary))
            try:
                self._connection.backup(target)
                copied = target.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
            finally:
                target.close()
            if int(copied) != version:
                return   # another process upgraded it meanwhile: this is not a copy of the older version
            try:
                if os.name == "nt":
                    os.rename(temporary, backup_path)   # refuses to replace an existing file
                else:
                    os.link(temporary, backup_path)     # likewise
            except FileExistsError:
                pass
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Run a block atomically; a nested block joins the outer transaction.

        A COMMIT that fails (such as on a deferred link that does not hold) is
        rolled back too: SQLite leaves it open, holding the write lock.
        """

        if self._connection.in_transaction:
            yield
            return
        self._connection.execute("BEGIN IMMEDIATE")
        hook = getattr(self, "before_commit", None)
        start = self._connection.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0] if hook else 0
        try:
            yield
            if hook:   # sees this transaction's changes, which commit with what it writes
                hook(start)
            self._connection.execute("COMMIT")
        except BaseException:
            if self._connection.in_transaction:  # some errors end the transaction themselves
                self._connection.execute("ROLLBACK")
            raise

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        """Read a block as one consistent view: a write committing meanwhile is seen whole or not at all. A block
        inside a transaction already has one."""

        if self._connection.in_transaction:
            yield
            return
        self._connection.execute("BEGIN")
        try:
            yield
        finally:
            if self._connection.in_transaction:
                self._connection.execute("COMMIT")

    def ensure_project(self, identity: ProjectIdentity, now: str) -> None:
        """Record a project known only by its remote, leaving any existing entry as it is."""

        self._connection.execute(
            "INSERT INTO projects (id, name, remote, created_at, last_seen_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO NOTHING",
            (identity.id, identity.name, identity.remote, now, now),
        )

    def touch_project(self, identity: ProjectIdentity, now: str) -> None:
        with self.transaction():
            self._connection.execute(
                "INSERT INTO projects (id, name, remote, created_at, last_seen_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET name = excluded.name, remote = excluded.remote, "
                "last_seen_at = excluded.last_seen_at",
                (identity.id, identity.name, identity.remote, now, now),
            )
            self._connection.execute(
                "INSERT INTO project_paths (project_id, path, last_seen_at) VALUES (?, ?, ?) "
                "ON CONFLICT (project_id, path) DO UPDATE SET last_seen_at = excluded.last_seen_at",
                (identity.id, identity.path_key, now),
            )

    def insert_record(
        self,
        *,
        record_id: str,
        kind: str,
        text: str,
        subjects: Sequence[str],
        tags: Sequence[str],
        scope: str,
        project_id: str | None,
        verification: str,
        source_kind: str,
        source_agent: str | None,
        content_hash: str,
        now: str,
        source_session: str | None = None,
        source_computer: str | None = None,
        confirmed_at: str | None = None,
        undated: bool = False,
        created_at: str | None = None,
    ) -> None:
        """``confirmed_at``: when its evidence was given, if not ``now`` (a chat learned late); ``undated``: unknown,
        so none (F3). A scoped correction may keep the original `created_at` for the freshness fallback when
        there is no confirmation date, while `updated_at` records the change."""

        refuse_secrets(text, *subjects, *tags)
        self._connection.execute(
            "INSERT INTO records (id, kind, text, subjects, tags, scope, project_id, status, verification, "
            "source_kind, source_agent, source_session, content_hash, created_at, updated_at, confirmed_at, "
            "source_computer) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record_id, kind, text, json.dumps(list(subjects)), json.dumps(list(tags)), scope, project_id,
                verification, source_kind, source_agent, source_session, content_hash, created_at or now, now,
                None if undated else (confirmed_at or now),
                source_computer or computer_name(),
            ),
        )

    def get(self, record_id: str) -> RecordRow | None:
        row = self._connection.execute(f"SELECT {_COLUMNS} {_FROM} WHERE r.id = ?", (record_id,)).fetchone()
        return RecordRow.from_row(row) if row else None

    def find_active_duplicate(self, content_hash: str, *, text: str | None = None) -> RecordRow | None:
        from .quotes import same_statement_text

        rows = self._connection.execute(
            f"SELECT {_COLUMNS} {_FROM} WHERE r.content_hash = ? AND r.status = 'active' ORDER BY r.seq",
            (content_hash,),
        ).fetchall()
        # Older hashes fold case: use them as an index, never as equality proof.
        return next((record for row in rows if (record := RecordRow.from_row(row))
                     and (text is None or same_statement_text(record.text, text))), None)

    def confirm(self, record_id: str, *, verification: str, now: str) -> None:
        """Evidence given now (the user's own word, or a check made now): the label and its date."""

        self._connection.execute(
            "UPDATE records SET verification = ?, confirmed_at = ?, updated_at = ? WHERE id = ?",
            (verification, now, now, record_id),
        )

    def set_confirmation(self, record_id: str, *, verification: str, confirmed_at: str | None, now: str) -> bool:
        """Set the label and the date of the evidence it stands on (``memory.confirmation_after``); True if it
        changed. The change time is ``now``; the confirmation keeps the time of its evidence (F3)."""

        cursor = self._connection.execute(
            "UPDATE records SET verification = ?, confirmed_at = ?, updated_at = ? "
            "WHERE id = ? AND (verification IS NOT ? OR confirmed_at IS NOT ?)",
            (verification, confirmed_at, now, record_id, verification, confirmed_at),
        )
        return cursor.rowcount == 1

    def promote_to_rule(self, record_id: str, *, agent: str | None, now: str,
                        confirmed_at: str | None | EllipsisType = ...) -> None:
        """The user's explicit promotion of an active memory, keeping its id and links. ``confirmed_at``: when the
        user said it, if not ``now`` (an import's date), or None when unknown (F3)."""

        self._connection.execute(
            "UPDATE records SET kind = 'rule', verification = 'user_stated', source_kind = 'user', "
            "source_agent = ?, updated_at = ?, confirmed_at = ? WHERE id = ? AND status = 'active'",
            (agent, now, now if confirmed_at is ... else confirmed_at, record_id),
        )

    def said_in_sessions(self, record_id: str) -> set[str]:
        """The chats a preference was said in: the learned chat it came from, and those of the user's words
        said again (reason ``memory.SAID_AGAIN``) and of the copies maintenance merged into it as duplicates,
        through any number of steps.

        Each chat counts once: a copy from a chat already counted adds nothing, and a memory saved without
        one (an agent's remember) adds none (N-M2), while a copy learned in another chat adds its own, even
        when it held the preference before newer words took over (R-L3). A preference the user changed does
        not count.

        CROSS JOIN keeps SQLite following the chain by its index: left to choose, it read every superseded
        memory at each step, which was most of a briefing's time on a large store.
        """

        rows = self._connection.execute(
            "WITH RECURSIVE chain(id, session) AS ("
            " SELECT id, source_session FROM records WHERE id = ?"
            " UNION SELECT r.id, r.source_session FROM chain c CROSS JOIN records r ON r.superseded_by = c.id"
            "  WHERE r.status = 'superseded' AND (r.retired_reason LIKE 'said again by the user%'"
            "   OR r.retired_reason LIKE 'maintenance: duplicate of%'))"
            " SELECT DISTINCT session FROM chain WHERE session IS NOT NULL AND session != ''",
            (record_id,),
        ).fetchall()
        return {row[0] for row in rows}

    def times_said(self, record_id: str) -> int:
        return len(self.said_in_sessions(record_id))

    def supersede(self, old_id: str, new_id: str, *, now: str, reason: str | None = None) -> None:
        self._connection.execute(
            "UPDATE records SET status = 'superseded', superseded_by = ?, retired_reason = ?, updated_at = ? "
            "WHERE id = ? AND status = 'active'",
            (new_id, scrub(reason), now, old_id),
        )

    def restore(self, record_id: str, *, verification: str, now: str, confirmed: bool = False) -> bool:
        """Make a retired or superseded memory active again; True if it changed.

        ``confirmed`` when the restore is itself new evidence (the user's own word): the date of its label
        becomes ``now``. Otherwise it keeps the date it had, since bringing a memory back observes nothing (F3).
        """

        cursor = self._connection.execute(
            "UPDATE records SET status = 'active', superseded_by = NULL, retired_reason = NULL, "
            "verification = ?, confirmed_at = CASE WHEN ? THEN ? ELSE confirmed_at END, updated_at = ? "
            "WHERE id = ? AND status != 'active'",
            (verification, 1 if confirmed else 0, now, now, record_id),
        )
        return cursor.rowcount == 1

    def list_inactive(self, *, limit: int) -> list[RecordRow]:
        """Retired and superseded memories, most recently changed first."""

        rows = self._connection.execute(
            f"SELECT {_COLUMNS} {_FROM} WHERE r.status != 'active' ORDER BY r.updated_at DESC, r.seq DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [RecordRow.from_row(row) for row in rows]

    def active_scopes(self) -> list[tuple[str, str | None]]:
        """Each scope that holds active memories: global first, then projects by size."""

        rows = self._connection.execute(
            "SELECT scope, project_id, COUNT(*) AS total FROM records WHERE status = 'active' "
            "GROUP BY scope, project_id ORDER BY scope = 'project', total DESC, project_id",
        ).fetchall()
        return [(row["scope"], row["project_id"]) for row in rows]

    def retire(self, record_id: str, *, reason: str | None, now: str) -> bool:
        cursor = self._connection.execute(
            "UPDATE records SET status = 'retired', retired_reason = ?, updated_at = ? "
            "WHERE id = ? AND status = 'active'",
            (scrub(reason), now, record_id),
        )
        return cursor.rowcount == 1

    def erase(self, record_ids: Sequence[str], *, now: str) -> list[str]:
        """Take the words of these memories out of everything kept here, at the user's request to delete them.

        Retiring leaves the text to be restored. This overwrites it, in the memory and in what was written about it
        (its headline, questions, requests to agents, the journal), as ordinary changes, so a server and the other
        computers overwrite theirs when they next sync. Backups keep what they hold until they age out.
        """

        connection, erased = self._connection, []
        self.overwrite_when_freed()
        with self.transaction():
            for record_id in dict.fromkeys(record_ids):
                changed = connection.execute(
                    "UPDATE records SET text = ?, subjects = '[]', tags = '[]', content_hash = ?, status = 'retired', "
                    "superseded_by = NULL, retired_reason = ?, source_session = NULL, updated_at = ? "
                    "WHERE id = ? AND text IS NOT ?",
                    (ERASED_TEXT, f"erased:{record_id}", ERASED_REASON, now, record_id, ERASED_TEXT)).rowcount
                if not changed:
                    continue
                erased.append(record_id)
                named = f'%"{record_id}"%'
                connection.execute("UPDATE record_notes SET headline = ?, written_at = ? WHERE record_id = ?",
                                   (ERASED_TEXT, now, record_id))
                for row in connection.execute("SELECT id, options, status FROM questions WHERE record_ids LIKE ?",
                                              (named,)).fetchall():
                    options = [{"key": item["key"], "label": item["key"]} for item in json.loads(row["options"])]
                    if row["status"] == "open":
                        self.close_question(row["id"], answer="withdrawn", now=now)
                    connection.execute("UPDATE questions SET prompt = ?, options = ?, answered_at = ? WHERE id = ?",
                                       (ERASED_TEXT, json.dumps(options), now, row["id"]))
                    connection.execute("UPDATE question_stages SET plain = NULL, labels = '{}', reason = NULL, "
                                       "findings = '[]', updated_at = ? WHERE question_id = ?", (now, row["id"]))
                    connection.execute("UPDATE agent_tasks SET prompt = ?, result = ?, status = 'done', "
                                       "updated_at = ? WHERE question_id = ?",
                                       (ERASED_TEXT, ERASED_TEXT, now, row["id"]))
                # What was written of the system it was filed under may repeat it: both are made again from what is left.
                connection.execute(
                    "UPDATE systems SET summary = '', gaps = '[]', profiled = NULL, updated_at = ? WHERE id IN "
                    "(SELECT system_id FROM record_notes WHERE record_id = ?) AND summary != ''", (now, record_id))
                for row in connection.execute("SELECT id, asset FROM systems WHERE asset LIKE ?", (named,)).fetchall():
                    connection.execute("UPDATE systems SET asset = ?, asset_from = NULL, updated_at = ? WHERE id = ?",
                                       (_without(row["asset"], record_id), now, row["id"]))
                connection.execute("DELETE FROM retired_into WHERE key = ? OR successor = ?", (record_id, record_id))
                connection.execute("DELETE FROM meta WHERE key IN (?, ?)",
                                   (f"learning.source.{record_id}", f"learning.source-review.{record_id}"))
            self._blank_events(set(erased))
            if erased:   # the search index lets go of the old words now, not at some later merge
                connection.execute("INSERT INTO records_fts(records_fts) VALUES ('optimize')")
        return erased

    def clear_erased(self) -> None:
        """What this computer's journal still says of memories another computer erased, once they arrive erased."""

        now = {row[0]: row[1] for row in self._connection.execute(
            "SELECT id, updated_at FROM records WHERE retired_reason = ?", (ERASED_REASON,))}
        if not now:
            return
        try:
            cleared = json.loads(self.get_meta(_CLEARED) or "{}")
        except ValueError:
            cleared = {}
        if not isinstance(cleared, dict):
            cleared = {}
        fresh = {record_id for record_id, at in now.items() if cleared.get(record_id) != at}
        if not fresh:
            return
        self._blank_events(fresh)
        self._connection.executemany("DELETE FROM retired_into WHERE key = ? OR successor = ?",
                                     [(record_id, record_id) for record_id in fresh])
        self.set_meta(_CLEARED, json.dumps(now))

    def _blank_events(self, record_ids: set[str]) -> None:
        """One reading of the journal, however many memories."""

        if not record_ids:
            return
        named = []
        for seq, ids in self._connection.execute(
                "SELECT seq, record_ids FROM events WHERE record_ids != '[]' AND summary IS NOT ?", (ERASED_TEXT,)):
            try:
                if not record_ids.isdisjoint(json.loads(ids)):
                    named.append((ERASED_TEXT, seq))
            except (ValueError, TypeError):
                continue
        self._connection.executemany("UPDATE events SET summary = ?, details = '{}' WHERE seq = ?", named)

    def overwrite_when_freed(self) -> None:
        """Freed space is overwritten from here on; it cannot be asked for within a transaction."""

        if not self._connection.in_transaction:
            self._connection.execute("PRAGMA secure_delete=ON")

    def empty_log(self) -> None:
        """Move the write-ahead log into the database, so replaced words do not stay in it; if another process is
        reading, SQLite does it later."""

        try:
            self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        except sqlite3.OperationalError:
            pass

    def forget_quotes(self, session: str) -> None:
        """Take what the journal quotes of a chat out of it; what was learned from the chat keeps its own words."""

        self._connection.execute(
            "UPDATE events SET details = json_remove(details, '$.evidence', '$.quote', '$.subjects'), summary = CASE WHEN "
            "outcome NOT IN ('saved', 'saved with a question', 'updated') THEN ? ELSE summary END WHERE kind = 'candidate' AND session = ?",
            (ERASED_TEXT, session))

    def _match_from(self, scope: str, project_id: str | None) -> str:
        """A project with at most one active memory needs at most one FTS probe.

        In that case a common word can cost more to look up across the whole store.
        Check only for a second record. The search itself still applies all filters.
        """
        if scope == "project" and self._connection.execute(
            "SELECT 1 FROM records WHERE status = 'active' AND scope = 'project' AND project_id = ? "
            "LIMIT 1 OFFSET 1", (project_id,),
        ).fetchone() is None:
            return "FROM records r CROSS JOIN records_fts ON r.seq = records_fts.rowid"
        return _FROM_MATCHES

    def search(
        self, match: str, *, project_id: str | None, scope: str, limit: int, other_projects: bool = False,
        system_kinds: Sequence[str] | None = None,
    ) -> list[tuple[RecordRow, float]]:
        """Full-text search; returns rows with their bm25 rank (lower is better)."""

        if other_projects:
            where, parameters = ("r.scope = 'project' AND r.project_id <> ?", (project_id,))
        else:
            where, parameters = _scope_filter(scope, project_id)
        if where is None:
            return []
        if system_kinds is not None:
            if not system_kinds:
                return []
            marks = ", ".join("?" for _ in system_kinds)
            where += (" AND EXISTS (SELECT 1 FROM record_notes n JOIN systems s ON s.id = n.system_id "
                      f"WHERE n.record_id = r.id AND s.kind IN ({marks}))")
            parameters = (*parameters, *system_kinds)
        source = _FROM_MATCHES if other_projects else self._match_from(scope, project_id)
        sql = (
            f"SELECT {_COLUMNS}, bm25(records_fts, 1.0, 2.0, 1.5) AS rank "
            f"{source} "
            "LEFT JOIN projects p ON p.id = r.project_id "
            f"WHERE records_fts MATCH ? AND r.status = 'active' AND {where} "
            "ORDER BY rank LIMIT ?"
        )
        try:
            rows = self._connection.execute(sql, (match, *parameters, limit)).fetchall()
        except sqlite3.OperationalError as exc:
            if "fts5" in str(exc).lower() or "syntax" in str(exc).lower():
                return []
            raise
        return [(RecordRow.from_row(row), float(row["rank"])) for row in rows]

    def count_matching(self, match: str, *, project_id: str | None, scope: str) -> int:
        """How many active memories in a recall scope match a full-text query."""

        where, parameters = _scope_filter(scope, project_id)
        if where is None or not match:
            return 0
        try:
            row = self._connection.execute(
                f"SELECT COUNT(*) {self._match_from(scope, project_id)} "
                f"WHERE records_fts MATCH ? AND r.status = 'active' AND {where}",
                (match, *parameters),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "fts5" in str(exc).lower() or "syntax" in str(exc).lower():
                return 0
            raise
        return int(row[0])

    def context_candidates(self, match: str, *, project_ids: Sequence[str], limit: int,
                           as_of: str | None = None) -> list[tuple[RecordRow, float]]:
        """Established context, filtered before the bounded FTS candidate limit.

        ``as_of`` supports conservative read-only evaluation: today's records
        created or changed after the decision are not historical evidence.
        This is separate from manual recall, which also returns unchecked leads.
        """
        ids = list(dict.fromkeys(project_ids))
        scope = "r.scope = 'global'"
        if ids:
            scope += f" OR r.project_id IN ({', '.join('?' for _ in ids)})"
        historical = " AND r.created_at <= ? AND r.updated_at <= ?" if as_of else ""
        sql = (
            f"SELECT {_COLUMNS}, bm25(records_fts, 1.0, 2.0, 1.5) AS rank "
            f"{_FROM_MATCHES} "
            "LEFT JOIN projects p ON p.id = r.project_id "
            f"WHERE records_fts MATCH ? AND r.status = 'active' AND ({scope}) "
            "AND r.verification IN ('observed', 'user_stated') "
            "AND r.tags NOT LIKE '%\"provisional\"%' AND r.tags NOT LIKE '%\"disputed\"%' "
            "AND NOT EXISTS (SELECT 1 FROM record_notes n WHERE n.record_id = r.id AND n.facet = 'status')"
            + historical + " ORDER BY rank LIMIT ?"
        )
        parameters = [match, *ids, *([as_of, as_of] if as_of else []), limit]
        try:
            rows = self._connection.execute(sql, parameters).fetchall()
        except sqlite3.OperationalError as exc:
            if "fts5" in str(exc).lower() or "syntax" in str(exc).lower():
                return []
            raise
        return [(RecordRow.from_row(row), float(row["rank"])) for row in rows]

    def substring_search(
        self, needle: str, *, project_id: str | None, scope: str, limit: int,
    ) -> list[RecordRow]:
        where, parameters = _scope_filter(scope, project_id)
        if where is None:
            return []
        pattern = "%" + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = self._connection.execute(
            f"SELECT {_COLUMNS} {_FROM} WHERE r.status = 'active' AND {where} "
            "AND (r.text LIKE ? ESCAPE '\\' OR r.subjects LIKE ? ESCAPE '\\') "
            "ORDER BY r.updated_at DESC LIMIT ?",
            (*parameters, pattern, pattern, limit),
        ).fetchall()
        return [RecordRow.from_row(row) for row in rows]

    def tagged_active(self, tag: str, *, session: str | None = None, limit: int = 1000) -> list[RecordRow]:
        """Active memories carrying ``tag``, oldest first; only those learned from ``session`` when it is given."""

        pattern = '%"' + tag.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + '"%'
        where, parameters = "r.tags LIKE ? ESCAPE '\\'", [pattern]
        if session is not None:
            where, parameters = where + " AND r.source_session = ?", [*parameters, session]
        rows = self._connection.execute(
            f"SELECT {_COLUMNS} {_FROM} WHERE r.status = 'active' AND {where} ORDER BY r.seq LIMIT ?",
            (*parameters, limit),
        ).fetchall()
        return [RecordRow.from_row(row) for row in rows]

    def ways_in(
        self, system_ids: Sequence[str], facets: Sequence[str], *, project_id: str | None, scope: str,
    ) -> list[tuple[RecordRow, str, str]]:
        """Active memories in a recall scope that the catalog filed under these systems with these facets (such
        as how to reach a system), each with its system and facet."""

        where, parameters = _scope_filter(scope, project_id)
        if where is None or not system_ids or not facets:
            return []
        rows = self._connection.execute(
            f"SELECT {_COLUMNS}, n.system_id AS note_system, n.facet AS note_facet {_FROM} "
            "JOIN record_notes n ON n.record_id = r.id "
            f"WHERE r.status = 'active' AND n.system_id IN ({', '.join('?' * len(system_ids))}) "
            f"AND n.facet IN ({', '.join('?' * len(facets))}) AND {where} ORDER BY r.seq",
            (*system_ids, *facets, *parameters),
        ).fetchall()
        return [(RecordRow.from_row(row), row["note_system"], row["note_facet"]) for row in rows]

    def with_facet(self, facet: str) -> list[RecordRow]:
        """Active memories the catalog filed under ``facet``."""

        rows = self._connection.execute(
            f"SELECT {_COLUMNS} {_FROM} JOIN record_notes n ON n.record_id = r.id "
            "WHERE r.status = 'active' AND n.facet = ? ORDER BY r.seq", (facet,),
        ).fetchall()
        return [RecordRow.from_row(row) for row in rows]

    def from_session(self, session: str, *, limit: int) -> list[RecordRow]:
        """The newest active memories learned from ``session``."""

        rows = self._connection.execute(
            f"SELECT {_COLUMNS} {_FROM} WHERE r.status = 'active' AND r.source_session = ? ORDER BY r.seq DESC "
            "LIMIT ?", (session, limit),
        ).fetchall()
        return [RecordRow.from_row(row) for row in rows]

    def list_active(
        self,
        *,
        project_id: str | None,
        scope: str,
        kinds: Sequence[str] = (),
        exclude_kinds: Sequence[str] = (),
        limit: int,
    ) -> list[RecordRow]:
        where, parameters = _kind_filter(scope, project_id, kinds, exclude_kinds)
        if where is None:
            return []
        rows = self._connection.execute(
            f"SELECT {_COLUMNS} {_FROM} WHERE r.status = 'active' AND {where} "
            "ORDER BY COALESCE(r.confirmed_at, r.created_at) DESC, r.seq DESC LIMIT ?",
            (*parameters, limit),
        ).fetchall()
        return [RecordRow.from_row(row) for row in rows]

    def count_active(
        self,
        *,
        project_id: str | None,
        scope: str,
        kinds: Sequence[str] = (),
        exclude_kinds: Sequence[str] = (),
    ) -> int:
        where, parameters = _kind_filter(scope, project_id, kinds, exclude_kinds)
        if where is None:
            return 0
        row = self._connection.execute(
            f"SELECT COUNT(*) AS total {_FROM} WHERE r.status = 'active' AND {where}", parameters,
        ).fetchone()
        return int(row["total"])

    def add_question(
        self, *, question_id: str, kind: str, prompt: str, record_ids: Sequence[str],
        options: Sequence[dict[str, str]], now: str,
    ) -> bool:
        """Queue a question unless an open one already covers the same memories; True if added.

        The check and the insert are one transaction, so two processes asking at once ask once.
        """

        from .question_schema import check_question

        check_question(kind, record_ids=record_ids, options=options)
        key = json.dumps(sorted(record_ids))
        with self.transaction():
            for row in self._connection.execute(
                "SELECT record_ids FROM questions WHERE status = 'open' AND kind = ?", (kind,),
            ).fetchall():
                if json.dumps(sorted(json.loads(row[0]))) == key:
                    return False
            self._connection.execute(
                "INSERT INTO questions (id, kind, prompt, record_ids, options, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'open', ?)",
                (question_id, kind, scrub(prompt), json.dumps(list(record_ids)), json.dumps(scrub(list(options))),
                 now),
            )
        return True

    def open_questions(self, *, limit: int) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT id, kind, prompt, record_ids, options, created_at FROM questions "
            "WHERE status = 'open' ORDER BY seq LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {"id": row[0], "kind": row[1], "prompt": row[2], "record_ids": json.loads(row[3]),
             "options": json.loads(row[4]), "created_at": row[5]}
            for row in rows
        ]

    def question(self, question_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT id, kind, prompt, record_ids, options, status, answer FROM questions WHERE id = ?",
            (question_id,),
        ).fetchone()
        if row is None:
            return None
        return {"id": row[0], "kind": row[1], "prompt": row[2], "record_ids": json.loads(row[3]),
                "options": json.loads(row[4]), "status": row[5], "answer": row[6]}

    def close_question(self, question_id: str, *, answer: str, now: str) -> bool:
        """Record the answer to an open question; False when it was no longer open (answered meanwhile)."""

        cursor = self._connection.execute(
            "UPDATE questions SET status = 'answered', answer = ?, answered_at = ? WHERE id = ? AND status = 'open'",
            (scrub(answer), now, question_id),
        )
        if cursor.rowcount != 1:
            return False
        # "disputed" (``memory.DISPUTED_TAG``) means a question is checking the memory: no question, no dispute.
        row = self._connection.execute("SELECT record_ids FROM questions WHERE id = ?", (question_id,)).fetchone()
        still_open = {record_id for question in self.open_questions(limit=-1) for record_id in question["record_ids"]}
        for record_id in json.loads(row["record_ids"] or "[]") if row else []:
            record = self.get(record_id)
            if record is not None and DISPUTED in record.tags and record_id not in still_open:
                self.set_tags(record_id, [tag for tag in record.tags if tag != DISPUTED], now=now)
        return True

    def answered_questions(self, *, limit: int) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT id, kind, prompt, record_ids, answer, answered_at FROM questions WHERE status = 'answered' "
            "ORDER BY answered_at DESC, seq DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {"id": row[0], "kind": row[1], "prompt": row[2], "record_ids": json.loads(row[3]), "answer": row[4],
             "answered_at": row[5]}
            for row in rows
        ]

    # --- The catalog: systems, and each memory's note (plain summary, system, part of the profile) ---

    def systems_list(self) -> list[dict[str, Any]]:
        rows = self._connection.execute("SELECT * FROM systems ORDER BY name COLLATE NOCASE").fetchall()
        return [_system_dict(row) for row in rows]

    def system(self, system_id: str) -> dict[str, Any] | None:
        row = self._connection.execute("SELECT * FROM systems WHERE id = ?", (system_id,)).fetchone()
        return _system_dict(row) if row else None

    def upsert_system(
        self, *, system_id: str, name: str, area: str, kind: str, aliases: Sequence[str], now: str,
    ) -> None:
        """Add a system, or update its name, area, and kind and add to its aliases."""

        existing = self.system(system_id)
        merged = list(dict.fromkeys([*(existing["aliases"] if existing else []), *scrub(list(aliases))]))
        name = scrub(name)
        self._connection.execute(
            "INSERT INTO systems (id, name, area, kind, aliases, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET name = excluded.name, area = excluded.area, kind = excluded.kind, "
            "aliases = excluded.aliases, updated_at = excluded.updated_at",
            (system_id, name, area, kind, json.dumps(merged), now, now),
        )

    def set_system_aliases(self, system_id: str, *, aliases: Sequence[str], now: str) -> None:
        """Replace a system's aliases, such as after the catalog corrected them."""

        self._connection.execute(
            "UPDATE systems SET aliases = ?, updated_at = ? WHERE id = ?",
            (json.dumps(list(dict.fromkeys(scrub(list(aliases))))), now, system_id),
        )

    def set_system_profile(self, system_id: str, *, summary: str, gaps: Sequence[str], profiled: str, now: str) -> None:
        self._connection.execute(
            "UPDATE systems SET summary = ?, gaps = ?, profiled = ?, updated_at = ? WHERE id = ?",
            (scrub(summary), json.dumps(scrub(list(gaps))), profiled, now, system_id),
        )

    def set_system_asset(self, system_id: str, *, asset: str, asset_from: str, now: str) -> None:
        """Store a system's Inventory record (JSON text, already checked) and the memories it was filled from."""

        self._connection.execute(
            "UPDATE systems SET asset = ?, asset_from = ?, updated_at = ? WHERE id = ?",
            (asset, asset_from, now, system_id),
        )

    def observations(self, *, origin: str | None = None) -> list[dict[str, Any]]:
        """What linked sources report, each device's latest snapshot, with ``data`` read from its JSON."""

        query = "SELECT * FROM observations" + (" WHERE origin = ?" if origin else "") + " ORDER BY name COLLATE NOCASE"
        return [_observation_dict(row) for row in self._connection.execute(query, (origin,) if origin else ())]

    def observation(self, observation_id: str) -> dict[str, Any] | None:
        row = self._connection.execute("SELECT * FROM observations WHERE id = ?", (observation_id,)).fetchone()
        return _observation_dict(row) if row else None

    def put_observation(self, *, observation_id: str, source: str, origin: str, name: str, system_id: str | None,
                        data: str, changed_at: str, seen_at: str) -> None:
        """Add or replace a device's snapshot (the caller writes only when something in it changed)."""

        self._connection.execute(
            "INSERT INTO observations (id, source, origin, name, system_id, data, changed_at, seen_at, gone_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL) ON CONFLICT (id) DO UPDATE SET source = excluded.source, "
            "origin = excluded.origin, name = excluded.name, system_id = excluded.system_id, data = excluded.data, "
            "changed_at = excluded.changed_at, seen_at = excluded.seen_at, gone_at = NULL",
            (observation_id, source, origin, scrub(name), system_id, data, changed_at, seen_at),
        )

    def set_observation_seen(self, observation_id: str, *, seen_at: str) -> None:
        """When a source last reported a device unchanged: kept here only, so polling does not flood sync."""

        self._connection.execute("UPDATE observations SET seen_at = ? WHERE id = ?", (seen_at, observation_id))

    def set_observation_gone(self, observation_id: str, *, gone_at: str) -> None:
        self._connection.execute(
            "UPDATE observations SET gone_at = ?, changed_at = ? WHERE id = ? AND gone_at IS NULL",
            (gone_at, gone_at, observation_id))

    def set_system_asset_from(self, system_id: str, *, asset_from: str, now: str) -> None:
        """Mark a system's record as current for this state of its memories, leaving the record as it is."""

        self._connection.execute(
            "UPDATE systems SET asset_from = ?, updated_at = ? WHERE id = ?", (asset_from, now, system_id),
        )

    def set_system_profiled(self, system_id: str, *, profiled: str, now: str) -> None:
        """Mark a system as described for this state of its memories, leaving its summary and gaps as they are."""

        self._connection.execute(
            "UPDATE systems SET profiled = ?, updated_at = ? WHERE id = ?", (profiled, now, system_id),
        )

    def set_system_gaps(self, system_id: str, *, gaps: Sequence[str], now: str) -> None:
        """Replace only what a system's profile says is missing, such as after a gap was filled."""

        self._connection.execute(
            "UPDATE systems SET gaps = ?, updated_at = ? WHERE id = ?",
            (json.dumps(scrub(list(gaps))), now, system_id),
        )

    def set_note(
        self, record_id: str, *, headline: str, system_id: str | None, facet: str, written_by: str, now: str,
    ) -> None:
        self._connection.execute(
            "INSERT INTO record_notes (record_id, headline, system_id, facet, written_by, written_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (record_id) DO UPDATE SET headline = excluded.headline, "
            "system_id = excluded.system_id, facet = excluded.facet, written_by = excluded.written_by, "
            "written_at = excluded.written_at",
            (record_id, scrub(headline), system_id, facet, written_by, now),
        )

    def add_note(
        self, record_id: str, *, headline: str, system_id: str | None, facet: str, written_by: str, now: str,
    ) -> bool:
        """Give an active memory its first note; whether it was added.

        A note it already has, such as one the user wrote, stays, and a
        memory no longer active gets none.
        """

        cursor = self._connection.execute(
            "INSERT INTO record_notes (record_id, headline, system_id, facet, written_by, written_at) "
            "SELECT ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM records WHERE id = ? AND status = 'active') "
            "ON CONFLICT (record_id) DO NOTHING",
            (record_id, scrub(headline), system_id, facet, written_by, now, record_id),
        )
        return cursor.rowcount == 1

    def notes_for(self, record_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        if not record_ids:
            return {}
        rows = self._connection.execute(
            f"SELECT n.*, s.name AS system_name, s.area AS system_area FROM record_notes n "
            f"LEFT JOIN systems s ON s.id = n.system_id WHERE n.record_id IN ({', '.join('?' * len(record_ids))})",
            tuple(record_ids),
        ).fetchall()
        return {row["record_id"]: dict(row) for row in rows}

    def unnoted_records(self, *, limit: int) -> list[RecordRow]:
        """Active memories that have no note yet, oldest first."""

        rows = self._connection.execute(
            f"SELECT {_COLUMNS} {_FROM} WHERE r.status = 'active' "
            "AND NOT EXISTS (SELECT 1 FROM record_notes n WHERE n.record_id = r.id) ORDER BY r.seq LIMIT ?",
            (limit,),
        ).fetchall()
        return [RecordRow.from_row(row) for row in rows]

    def records_by_kinds(self, kinds: Sequence[str]) -> list[RecordRow]:
        """Active memories of these kinds, oldest first."""

        marks = ", ".join("?" * len(kinds))
        rows = self._connection.execute(
            f"SELECT {_COLUMNS} {_FROM} WHERE r.status = 'active' AND r.kind IN ({marks}) ORDER BY r.seq", tuple(kinds),
        ).fetchall()
        return [RecordRow.from_row(row) for row in rows]

    def count_unnoted(self) -> int:
        return int(self._connection.execute(
            "SELECT COUNT(*) FROM records r WHERE r.status = 'active' "
            "AND NOT EXISTS (SELECT 1 FROM record_notes n WHERE n.record_id = r.id)",
        ).fetchone()[0])

    def noted_records(self) -> list[dict[str, Any]]:
        """Every active memory that has a note, with the note (``headline``, ``facet``, ``system_id``)."""

        rows = self._connection.execute(
            f"SELECT {_COLUMNS}, r.recall_count, r.last_used_at, n.headline, n.facet, n.system_id {_FROM} "
            "JOIN record_notes n ON n.record_id = r.id WHERE r.status = 'active' ORDER BY r.seq",
        ).fetchall()
        found = []
        for row in rows:
            item = _record_dict(row)
            item["headline"], item["facet"], item["system_id"] = row["headline"], row["facet"], row["system_id"]
            found.append(item)
        return found

    def system_records(self, system_id: str | None) -> list[dict[str, Any]]:
        """The active memories filed under a system (None: filed under no system), with their notes."""

        condition = "n.system_id = ?" if system_id is not None else "n.system_id IS NULL"
        rows = self._connection.execute(
            f"SELECT {_COLUMNS}, r.recall_count, r.last_used_at, n.headline, n.facet {_FROM} "
            f"JOIN record_notes n ON n.record_id = r.id WHERE r.status = 'active' AND {condition} "
            "ORDER BY r.seq",
            (system_id,) if system_id is not None else (),
        ).fetchall()
        found = []
        for row in rows:
            item = _record_dict(row)
            item["headline"], item["facet"] = row["headline"], row["facet"]
            found.append(item)
        return found

    def contents(
        self, project_id: str, *, extra_systems: Sequence[str] = (), since: str | None = None,
        include_rules: bool = False,
    ) -> list[dict[str, Any]]:
        """What is known for a project: its own active memories, and the shared (global) memories filed under
        the systems its own memories are filed under or under ``extra_systems``, newest first.

        Each item has the memory (``record``), its note (``headline``, ``facet``, ``system_id``,
        ``system_name``; empty until the memory is catalogued), and ``weight``: how many of the project's
        own memories are filed under the same system. ``since`` keeps only memories added from then on.
        """

        extra = tuple(extra_systems)
        conditions = ["r.status = 'active'"]
        parameters: list[Any] = [project_id, project_id]
        if not include_rules:
            conditions.append("r.kind != 'rule'")
        if since is not None:
            conditions.append("r.created_at >= ?")  # the same second as ``since`` counts; callers skip what they showed
            parameters.append(since)
        shared = "n.system_id IN (SELECT system_id FROM mine)"
        if extra:
            shared = f"({shared} OR n.system_id IN ({', '.join('?' * len(extra))}))"
        rows = self._connection.execute(
            "WITH mine AS (SELECT n.system_id AS system_id, COUNT(*) AS weight FROM records r "
            "JOIN record_notes n ON n.record_id = r.id WHERE r.status = 'active' AND r.scope = 'project' "
            "AND r.project_id = ? AND n.system_id IS NOT NULL GROUP BY n.system_id) "
            f"SELECT {_COLUMNS}, n.headline, n.facet, n.system_id, s.name AS system_name, "
            "COALESCE(m.weight, 0) AS weight "
            f"{_FROM} LEFT JOIN record_notes n ON n.record_id = r.id LEFT JOIN systems s ON s.id = n.system_id "
            "LEFT JOIN mine m ON m.system_id = n.system_id "
            f"WHERE {' AND '.join(conditions)} AND (r.project_id = ? OR (r.scope = 'global' AND {shared})) "
            "ORDER BY COALESCE(r.confirmed_at, r.created_at) DESC, r.seq DESC",
            (parameters[0], *parameters[2:], parameters[1], *extra),
        ).fetchall()
        return [
            {"record": RecordRow.from_row(row), "headline": row["headline"], "facet": row["facet"],
             "system_id": row["system_id"], "system_name": row["system_name"], "weight": int(row["weight"])}
            for row in rows
        ]

    def set_tags(self, record_id: str, tags: Sequence[str], *, now: str) -> None:
        """Replace a memory's tags. A new tag holding a secret is refused; one it already had is kept, so taking
        a tag off a memory saved before the screening knew a shape is never blocked."""

        current = self.get(record_id)
        refuse_secrets(*(tag for tag in tags if current is None or tag not in current.tags))
        self._connection.execute(
            "UPDATE records SET tags = ?, updated_at = ? WHERE id = ?",
            (json.dumps(list(tags)), now, record_id),
        )

    def project_system_ids(self, project_id: str) -> set[str]:
        """The systems a project's own active memories are filed under."""

        rows = self._connection.execute(
            "SELECT DISTINCT n.system_id FROM records r JOIN record_notes n ON n.record_id = r.id "
            "WHERE r.status = 'active' AND r.scope = 'project' AND r.project_id = ? AND n.system_id IS NOT NULL",
            (project_id,),
        ).fetchall()
        return {row[0] for row in rows}

    def move_record(self, record_id: str, *, project_id: str, content_hash: str, now: str) -> bool:
        """File an active project memory under another project."""

        cursor = self._connection.execute(
            "UPDATE records SET project_id = ?, content_hash = ?, updated_at = ? "
            "WHERE id = ? AND status = 'active' AND scope = 'project'",
            (project_id, content_hash, now, record_id),
        )
        return cursor.rowcount == 1

    def refile_record(self, record_id: str, *, project_id: str, content_hash: str) -> None:
        """File a retired or replaced memory under another project, keeping when it last changed."""

        self._connection.execute(
            "UPDATE records SET project_id = ?, content_hash = ? WHERE id = ? AND status != 'active'",
            (project_id, content_hash, record_id),
        )

    def project_row(self, project_id: str) -> dict[str, Any] | None:
        row = self._connection.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return dict(row) if row else None

    def project_holds_anything(self, project_id: str) -> bool:
        """Whether any memory, agent request, or folder still belongs to a project."""

        row = self._connection.execute(
            "SELECT EXISTS (SELECT 1 FROM records WHERE status IN ('active', 'superseded', 'retired') "
            "AND scope = 'project' AND project_id = ?) "
            "OR EXISTS (SELECT 1 FROM project_paths WHERE project_id = ?) "
            "OR EXISTS (SELECT 1 FROM agent_tasks WHERE project_id = ?)",
            (project_id, project_id, project_id),
        ).fetchone()
        return bool(row[0])

    def project_records(self, project_id: str) -> list[RecordRow]:
        """All of a project's own memories, retired and replaced ones too, oldest first."""

        rows = self._connection.execute(
            f"SELECT {_COLUMNS} {_FROM} WHERE r.project_id = ? ORDER BY r.seq", (project_id,),
        ).fetchall()
        return [RecordRow.from_row(row) for row in rows]

    def move_project_tasks(self, old_id: str, new_id: str, *, now: str) -> int:
        cursor = self._connection.execute(
            "UPDATE agent_tasks SET project_id = ?, updated_at = ? WHERE project_id = ?", (new_id, now, old_id),
        )
        return cursor.rowcount

    def move_project_paths(self, old_id: str, new_id: str) -> None:
        """Give one project's folders to another (this computer's own list; it is not shared)."""

        self._connection.execute(
            "INSERT INTO project_paths (project_id, path, last_seen_at) SELECT ?, path, last_seen_at "
            "FROM project_paths WHERE project_id = ? ON CONFLICT (project_id, path) DO NOTHING",
            (new_id, old_id),
        )
        self._connection.execute("DELETE FROM project_paths WHERE project_id = ?", (old_id,))

    def candidate_origin(self, record_id: str) -> tuple[str | None, str | None]:
        """The agent and project of the chat a memory was learned from, from its learning candidate.

        Each lookup reads every candidate in the journal (about a tenth of a second on a real database), and the
        app asks for it for each open question every few seconds, so an answer is remembered for a while: the
        candidate a memory came from rarely changes, but a project can be renamed and the journal is pruned, and
        "none found" can change when one is written."""

        if self.path is None:   # a database in memory has no name to remember answers by
            return self._candidate_origin(record_id)
        cache_key = (str(self.path), record_id)
        found = _ORIGINS.get(cache_key)
        if found is not None and time.monotonic() - found[0] < (
                _ORIGIN_SECONDS if found[1] is not None else _NO_ORIGIN_SECONDS):
            return found[1] or (None, None)
        origin = self._candidate_origin(record_id)
        if len(_ORIGINS) >= _ORIGINS_KEPT:
            _ORIGINS.clear()
        _ORIGINS[cache_key] = (time.monotonic(), origin if origin != (None, None) else None)
        return origin

    def _candidate_origin(self, record_id: str) -> tuple[str | None, str | None]:
        row = self._connection.execute(
            "SELECT e.agent, p.name FROM events e LEFT JOIN projects p ON p.id = e.project_id "
            "WHERE e.kind = 'candidate' AND e.record_ids LIKE ? ORDER BY e.seq LIMIT 1",
            (f'%"{record_id}"%',),
        ).fetchone()
        return (row[0], row[1]) if row else (None, None)

    def learned_from(self, session_id: str) -> bool:
        """Whether learning ever proposed a memory from this session, or any memory came from it."""

        row = self._connection.execute(
            "SELECT EXISTS (SELECT 1 FROM events WHERE kind = 'candidate' AND session = ?) "
            "OR EXISTS (SELECT 1 FROM records WHERE source_session = ?)", (session_id, session_id),
        ).fetchone()
        return bool(row[0])

    def project_named(self, name: str) -> dict[str, Any] | None:
        """The project called ``name`` (ignoring case), when exactly one is."""

        rows = self._connection.execute(
            "SELECT * FROM projects WHERE name = ? COLLATE NOCASE", (name,),
        ).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def all_project_paths(self) -> list[tuple[str, str, str]]:
        """Every folder any project was seen in, with the id and name of the project seen there last.

        A folder belongs to one project at a time: one whose repository gained or changed its remote
        belongs to its new project, not to the one it was before.
        """

        rows = self._connection.execute(
            "SELECT project_id, name, path FROM (SELECT pp.project_id, p.name, pp.path, ROW_NUMBER() OVER "
            "(PARTITION BY pp.path ORDER BY pp.last_seen_at DESC, pp.project_id) AS newest "
            "FROM project_paths pp JOIN projects p ON p.id = pp.project_id) WHERE newest = 1",
        ).fetchall()
        return [(row[0], row[1], row[2]) for row in rows]

    def project_paths(self, project_id: str) -> list[str]:
        """The folders a project was seen in, most recently seen first."""

        rows = self._connection.execute(
            "SELECT path FROM project_paths WHERE project_id = ? ORDER BY last_seen_at DESC", (project_id,),
        ).fetchall()
        return [row[0] for row in rows]

    def catalog_version(self) -> tuple[Any, ...]:
        """A cheap mark that changes when memories, their notes, or the systems change, for the app's caches.

        It is a hint, not a guarantee, so a cache keyed on it also expires after a while."""

        return tuple(self._connection.execute(
            "SELECT (SELECT COUNT(*) FROM records), (SELECT COUNT(*) FROM records WHERE status = 'active'), "
            "(SELECT MAX(seq) FROM records), (SELECT MAX(updated_at) FROM records), "
            "(SELECT COUNT(*) FROM record_notes), (SELECT MAX(written_at) FROM record_notes), "
            "(SELECT COUNT(*) FROM systems), (SELECT MAX(updated_at) FROM systems), "
            "(SELECT COUNT(*) FROM questions WHERE status = 'open'), "
            "(SELECT MAX(seq) FROM questions WHERE status = 'open'), "
            # A sync can change a row without moving any of the marks above; each one that received rows counts.
            "(SELECT MAX(seq) FROM events WHERE kind = 'sync' AND json_extract(details, '$.received') > 0)",
        ).fetchone())

    def system_memory_counts(self) -> dict[str | None, int]:
        rows = self._connection.execute(
            "SELECT n.system_id, COUNT(*) FROM record_notes n JOIN records r ON r.id = n.record_id "
            "WHERE r.status = 'active' GROUP BY n.system_id",
        ).fetchall()
        return {row[0]: int(row[1]) for row in rows}

    # --- Question stages and agent tasks ---

    def question_stage(self, question_id: str) -> dict[str, Any] | None:
        row = self._connection.execute("SELECT * FROM question_stages WHERE question_id = ?", (question_id,)).fetchone()
        if row is None:
            return None
        return {**dict(row), "labels": json.loads(row["labels"]), "findings": json.loads(row["findings"])}

    def set_question_stage(
        self, question_id: str, *, stage: str, now: str, plain: str | None = None,
        labels: dict[str, str] | None = None, reason: str | None = None, finding: str | None = None,
    ) -> None:
        """Move a question to a stage, keeping earlier plain wording and findings unless new ones are given."""

        current = self.question_stage(question_id) or {"plain": None, "labels": {}, "reason": None, "findings": []}
        findings = current["findings"] + ([scrub(finding)] if finding else [])
        plain, labels, reason = scrub(plain), scrub(labels), scrub(reason)
        self._connection.execute(
            "INSERT INTO question_stages (question_id, stage, plain, labels, reason, findings, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (question_id) DO UPDATE SET stage = excluded.stage, "
            "plain = excluded.plain, labels = excluded.labels, reason = excluded.reason, "
            "findings = excluded.findings, updated_at = excluded.updated_at",
            (question_id, stage, plain if plain is not None else current["plain"],
             json.dumps(labels if labels is not None else current["labels"]),
             reason if reason is not None else current["reason"], json.dumps(findings[-10:]), now),
        )

    def add_task(
        self, *, task_id: str, kind: str, prompt: str, now: str, question_id: str | None = None,
        system_id: str | None = None, project_id: str | None = None, facet: str | None = None,
    ) -> None:
        self._connection.execute(
            "INSERT INTO agent_tasks (id, kind, question_id, system_id, project_id, facet, prompt, status, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
            (task_id, kind, question_id, system_id, project_id, facet, scrub(prompt), now, now),
        )

    def task(self, task_id: str) -> dict[str, Any] | None:
        row = self._connection.execute("SELECT * FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    def tasks(self, *, status: str | None = "open", kind: str | None = None, question_id: str | None = None,
              system_id: str | None = None) -> list[dict[str, Any]]:
        clauses, parameters = ["1 = 1"], []
        for column, value in (("status", status), ("kind", kind), ("question_id", question_id),
                              ("system_id", system_id)):
            if value is not None:
                clauses.append(f"{column} = ?")
                parameters.append(value)
        rows = self._connection.execute(
            f"SELECT * FROM agent_tasks WHERE {' AND '.join(clauses)} ORDER BY created_at, id", parameters,
        ).fetchall()
        return [dict(row) for row in rows]

    def offer_task(self, task: dict[str, Any], *, now: str) -> bool:
        """Count a showing of an open task, unless it changed since ``task`` was read (settled, or shown to another
        chat); whether it was counted. Only a counted showing may be shown (``review.offer_tasks``)."""

        return self._connection.execute(
            "UPDATE agent_tasks SET offered = offered + 1, updated_at = ? "
            "WHERE id = ? AND status = 'open' AND offered = ? AND updated_at = ?",
            (now, task["id"], task["offered"], task["updated_at"]),
        ).rowcount == 1

    def update_task(self, task_id: str, *, now: str, status: str | None = None, result: str | None = None) -> None:
        self._connection.execute(
            "UPDATE agent_tasks SET status = COALESCE(?, status), result = COALESCE(?, result), updated_at = ? "
            "WHERE id = ?",
            (status, scrub(result), now, task_id),
        )

    def conflicting_ids(self, shown: list[str]) -> list[str]:
        """Only identify conflicts for records visible in this answer."""
        if not shown:
            return []
        rows = self._connection.execute(
            "SELECT record_ids FROM questions WHERE status = 'open' AND kind = 'conflict'")
        held = {key for row in rows for key in json.loads(row[0])}
        return [key for key in shown if key in held]

    def open_question_record_ids(self, *, except_id: str | None = None) -> set[str]:
        """The memories an open question is about, which maintenance and corrections leave alone. An unresolved
        disagreement holds its memories too: a merge or a partial correction would replace one with a copy that
        still disagrees, while the question about the original closed."""

        ids: set[str] = set()
        for row in self._connection.execute("SELECT id, record_ids FROM questions WHERE status = 'open'"):
            if row[0] != except_id:
                ids.update(json.loads(row[1]))
        return ids

    def review(self, fingerprint: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT scope_key, reviewed_at, outcome, failures FROM reviews WHERE fingerprint = ?", (fingerprint,),
        ).fetchone()
        return dict(row) if row else None

    def last_review(self, scope_key: str | None = None) -> str | None:
        """When a group (in one scope, or anywhere) was last reviewed successfully."""

        sql = "SELECT MAX(reviewed_at) FROM reviews WHERE outcome = 'reviewed'"
        parameters: tuple[Any, ...] = ()
        if scope_key is not None:
            sql += " AND scope_key = ?"
            parameters = (scope_key,)
        return self._connection.execute(sql, parameters).fetchone()[0]

    def last_maintenance(self) -> str | None:
        """When maintenance last made a model call: from the journal, else from its own reviews, never from those
        of command tagging (2026-10-11: ``stats`` showed that morning's tagging, and maintenance had made no call
        in 13 days)."""

        found = maintenance_record(self._connection)["last_call"]
        if found:
            return found
        return self._connection.execute(
            "SELECT MAX(reviewed_at) FROM reviews WHERE outcome = 'reviewed' "
            "AND (scope_key = 'global' OR scope_key LIKE 'project:%')"
        ).fetchone()[0]

    def review_states(self, fingerprints: Sequence[str]) -> dict[str, dict]:
        """The receipts for these exact fingerprints, queried in bounded chunks."""

        found: dict[str, dict] = {}
        keys = list(dict.fromkeys(fingerprints))
        for start in range(0, len(keys), 500):
            chunk = keys[start:start + 500]
            rows = self._connection.execute(
                f"SELECT fingerprint, scope_key, reviewed_at, outcome, failures FROM reviews WHERE fingerprint IN "
                f"({', '.join('?' for _ in chunk)})", chunk,
            )
            found.update((row["fingerprint"], dict(row)) for row in rows)
        return found

    def reviewed(self, fingerprints: Sequence[str]) -> dict[str, str]:
        """When each of these fingerprints was last reviewed successfully."""

        return {key: row["reviewed_at"] for key, row in self.review_states(fingerprints).items()
                if row["outcome"] == "reviewed"}

    def record_review(self, fingerprint: str, *, scope_key: str, outcome: str, now: str) -> None:
        """Remember a group's review; a failure counts toward giving up on that exact group."""

        self._connection.execute(
            "INSERT INTO reviews (fingerprint, scope_key, reviewed_at, outcome, failures) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (fingerprint) DO UPDATE SET scope_key = excluded.scope_key, "
            "reviewed_at = excluded.reviewed_at, "
            "outcome = excluded.outcome, failures = reviews.failures + excluded.failures",
            (fingerprint, scope_key, now, outcome, 1 if outcome == "failed" else 0),
        )

    def delete_review(self, fingerprint: str) -> None:
        self._connection.execute("DELETE FROM reviews WHERE fingerprint = ?", (fingerprint,))

    def prune_reviews(self, *, before: str, keep: set[str] | None = None) -> None:
        if not keep:
            self._connection.execute("DELETE FROM reviews WHERE reviewed_at < ?", (before,))
            return
        expired = self._connection.execute("SELECT fingerprint FROM reviews WHERE reviewed_at < ?", (before,)).fetchall()
        # The age check repeats in the delete: a receipt refreshed after the select (a sync, another writer)
        # is no longer expired and stays.
        self._connection.executemany("DELETE FROM reviews WHERE fingerprint = ? AND reviewed_at < ?",
                                     ((row[0], before) for row in expired if row[0] not in keep))

    def count_changed_by(self, reason_prefix: str, *, since: str) -> int:
        """Memories retired or superseded since ``since`` with a reason starting with ``reason_prefix``."""

        return int(self._connection.execute(
            "SELECT COUNT(*) FROM records WHERE status != 'active' AND retired_reason LIKE ? AND updated_at >= ?",
            (reason_prefix.replace("%", "") + "%", since),
        ).fetchone()[0])

    def count_open_questions(self) -> int:
        return int(self._connection.execute("SELECT COUNT(*) FROM questions WHERE status = 'open'").fetchone()[0])

    def get_meta(self, key: str) -> str | None:
        row = self._connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self._connection.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def set_verification(self, record_id: str, verification: str, *, now: str) -> None:
        self._connection.execute(
            "UPDATE records SET verification = ?, confirmed_at = ?, updated_at = ? WHERE id = ?",
            (verification, now, now, record_id),
        )

    def log_usage(
        self,
        *,
        at: str,
        operation: str,
        agent: str | None,
        project_id: str | None,
        query: str | None,
        record_ids: Sequence[str],
    ) -> None:
        """Record one recall or briefing and count each memory it returned."""

        with self.transaction():
            self._connection.execute(
                "INSERT INTO usage (at, operation, agent, project_id, query, result_count, result_ids) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (at, operation, agent, project_id, query, len(record_ids), json.dumps(list(record_ids))),
            )
            if record_ids:
                self._connection.execute(
                    f"UPDATE records SET recall_count = recall_count + 1, last_used_at = ? "
                    f"WHERE id IN ({', '.join('?' * len(record_ids))})",
                    (at, *record_ids),
                )

    def add_event(
        self,
        *,
        at: str,
        kind: str,
        summary: str,
        outcome: str | None = None,
        agent: str | None = None,
        project_id: str | None = None,
        session: str | None = None,
        run_id: str | None = None,
        record_ids: Sequence[str] = (),
        details: dict[str, Any] | None = None,
    ) -> None:
        """Add one entry to the activity journal (see ``journal``, which cleans it first)."""

        self._connection.execute(
            "INSERT INTO events (at, kind, outcome, agent, project_id, session, run_id, summary, record_ids, details) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (at, kind, outcome, agent, project_id, session, run_id, summary,
             json.dumps(list(record_ids)), json.dumps(details or {}, ensure_ascii=False)),
        )

    def events(
        self,
        *,
        kinds: Sequence[str] = (),
        exclude_kinds: Sequence[str] = (),
        outcome: str | None = None,
        run_id: str | None = None,
        record_id: str | None = None,
        since: str | None = None,
        before: int | None = None,
        after: int | None = None,
        oldest_first: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Journal entries, newest first (``oldest_first``: the other way); ``before`` is a ``seq`` for paging
        back, ``after`` one for what is new."""

        clauses: list[str] = []
        parameters: list[Any] = []
        if kinds:
            clauses.append(f"e.kind IN ({', '.join('?' * len(kinds))})")
            parameters.extend(kinds)
        if exclude_kinds:
            clauses.append(f"e.kind NOT IN ({', '.join('?' * len(exclude_kinds))})")
            parameters.extend(exclude_kinds)
        for column, value in (("e.outcome", outcome), ("e.run_id", run_id)):
            if value is not None:
                clauses.append(f"{column} = ?")
                parameters.append(value)
        if record_id is not None:
            clauses.append("e.record_ids LIKE ?")
            parameters.append(f'%"{record_id}"%')
        if since is not None:
            clauses.append("e.at >= ?")
            parameters.append(since)
        if before is not None:
            clauses.append("e.seq < ?")
            parameters.append(before)
        if after is not None:
            clauses.append("e.seq > ?")
            parameters.append(after)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._connection.execute(
            "SELECT e.seq, e.at, e.kind, e.outcome, e.agent, e.project_id, p.name AS project_name, e.session, "
            f"e.run_id, e.summary, e.record_ids, e.details FROM events e LEFT JOIN projects p ON p.id = e.project_id "
            f"{where} ORDER BY e.seq {'ASC' if oldest_first else 'DESC'} LIMIT ?",
            (*parameters, limit),
        ).fetchall()
        return [
            {**dict(row), "record_ids": json.loads(row["record_ids"]), "details": json.loads(row["details"])}
            for row in rows
        ]

    def latest_event(self) -> int:
        """The ``seq`` of the newest journal entry, 0 when there is none."""

        return int(self._connection.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])

    def event_projects(self, *, since: str, kinds: Sequence[str]) -> list[dict[str, Any]]:
        """The projects journal entries of these kinds named since ``since``: name, entries, and the latest time."""

        rows = self._connection.execute(
            f"SELECT p.name, COUNT(*), MAX(e.at) FROM events e JOIN projects p ON p.id = e.project_id "
            f"WHERE e.at >= ? AND e.kind IN ({', '.join('?' * len(kinds))}) GROUP BY p.id ORDER BY MAX(e.at) DESC",
            (since, *kinds),
        ).fetchall()
        return [{"name": row[0], "events": int(row[1]), "last": row[2]} for row in rows]

    def uses_of(self, record_id: str, *, since: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        """The briefings and searches that returned this memory, oldest first, from ``since`` on."""

        rows = self._connection.execute(
            "SELECT u.at, u.operation, u.agent, p.name AS project_name, u.query, u.result_count, u.result_ids "
            "FROM usage u LEFT JOIN projects p ON p.id = u.project_id WHERE u.result_ids LIKE ? AND u.at >= ? "
            "ORDER BY u.seq LIMIT ?",
            (f'%"{record_id}"%', since or "", limit),
        ).fetchall()
        found = []
        for row in rows:
            ids = json.loads(row["result_ids"])
            found.append({"at": row["at"], "operation": row["operation"], "agent": row["agent"],
                          "project_name": row["project_name"], "query": row["query"],
                          "results": int(row["result_count"]),
                          "position": ids.index(record_id) + 1 if record_id in ids else None})
        return found

    def used_since(self, since: str) -> dict[str, str]:
        """Each memory a briefing or search returned since ``since``, with the last time it did."""

        found: dict[str, str] = {}
        for at, result_ids in self._connection.execute(
                "SELECT at, result_ids FROM usage WHERE at >= ? AND result_count > 0 ORDER BY seq", (since,)):
            for record_id in json.loads(result_ids):
                found[record_id] = at
        return found

    def event_counts(self, *, since: str, kinds: Sequence[str] = ()) -> dict[tuple[str, str | None], int]:
        """How many journal entries of each kind and outcome there are since ``since``."""

        sql = "SELECT kind, outcome, COUNT(*) FROM events WHERE at >= ?"
        parameters: list[Any] = [since]
        if kinds:
            sql += f" AND kind IN ({', '.join('?' * len(kinds))})"
            parameters.extend(kinds)
        rows = self._connection.execute(sql + " GROUP BY kind, outcome", parameters).fetchall()
        return {(row[0], row[1]): int(row[2]) for row in rows}

    def candidate_summary(self, *, since: str) -> dict[str, dict[str, int]]:
        """What happened to learning candidates since ``since``: counts by outcome and by rejection reason."""

        outcomes = {
            str(row[0]): int(row[1]) for row in self._connection.execute(
                "SELECT outcome, COUNT(*) FROM events WHERE kind = 'candidate' AND at >= ? GROUP BY outcome", (since,),
            ).fetchall()
        }
        reasons = {
            str(row[0] or "unknown"): int(row[1]) for row in self._connection.execute(
                "SELECT json_extract(details, '$.reason'), COUNT(*) FROM events "
                "WHERE kind = 'candidate' AND outcome = 'rejected' AND at >= ? GROUP BY 1 ORDER BY 2 DESC", (since,),
            ).fetchall()
        }
        return {"outcomes": outcomes, "reasons": reasons}

    def prune_events(self, *, before: str) -> int:
        return self._connection.execute("DELETE FROM events WHERE at < ?", (before,)).rowcount

    def roll_up_usage(self, *, before: str, sent_up_to: int | None = None) -> int:
        """Fold the uses made before ``before`` into each memory's totals and drop them; returns how many went.

        "Used N times" is each memory's own counter, and ``record_details``
        adds the totals to the uses still kept, so what a memory shows stays
        the same. ``sent_up_to`` keeps the uses not yet sent to a server.
        """

        condition, values = "at < ?", [before]
        if sent_up_to is not None:
            condition, values = condition + " AND seq <= ?", [before, sent_up_to]
        with self.transaction():
            totals: dict[tuple[str, str], int] = {}
            for operation, result_ids in self._connection.execute(
                f"SELECT operation, result_ids FROM usage WHERE {condition}", values,
            ).fetchall():
                try:
                    ids = json.loads(result_ids)
                except ValueError:
                    continue
                for record_id in set(ids) if isinstance(ids, list) else ():
                    if isinstance(record_id, str):
                        totals[(record_id, operation)] = totals.get((record_id, operation), 0) + 1
            self._connection.executemany(
                "INSERT INTO usage_totals (record_id, operation, uses) VALUES (?, ?, ?) "
                "ON CONFLICT (record_id, operation) DO UPDATE SET uses = uses + excluded.uses",
                [(record_id, operation, count) for (record_id, operation), count in totals.items()],
            )
            return self._connection.execute(f"DELETE FROM usage WHERE {condition}", values).rowcount

    def browse(
        self,
        *,
        status: str = "active",
        project_id: str | None = None,
        global_only: bool = False,
        kind: str | None = None,
        verification: str | None = None,
        origin: str | None = None,
        unused: bool = False,
        system: str | None = None,
        ids: Sequence[str] | None = None,
        order: str = "recent",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Memories for the app's list, with how often each was used, and the total that match.

        ``origin`` is user, learner, import, or agent; ``ids`` limits the list to
        those memories, in the given order when ``order`` is "ids".
        """

        clauses = ["r.status = 'active'" if status == "active" else "r.status != 'active'"]
        parameters: list[Any] = []
        if project_id is not None:
            clauses.append("r.project_id = ?")
            parameters.append(project_id)
        elif global_only:
            clauses.append("r.scope = 'global'")
        for column, value in (("r.kind", kind), ("r.verification", verification)):
            if value is not None:
                clauses.append(f"{column} = ?")
                parameters.append(value)
        if origin is not None:
            clauses.append(_ORIGIN_FILTERS[origin])
        if unused:
            clauses.append("r.recall_count = 0")
        if system == "none":
            clauses.append("NOT EXISTS (SELECT 1 FROM record_notes n WHERE n.record_id = r.id AND n.system_id IS NOT NULL)")
        elif system is not None:
            clauses.append("EXISTS (SELECT 1 FROM record_notes n WHERE n.record_id = r.id AND n.system_id = ?)")
            parameters.append(system)
        if ids is not None:
            if not ids:
                return [], 0
            clauses.append(f"r.id IN ({', '.join('?' * len(ids))})")
            parameters.extend(ids)
        where = " AND ".join(clauses)
        total = int(self._connection.execute(f"SELECT COUNT(*) {_FROM} WHERE {where}", parameters).fetchone()[0])
        ordering = _BROWSE_ORDERS.get(order, _BROWSE_ORDERS["recent"])
        rows = self._connection.execute(
            f"SELECT {_COLUMNS}, r.recall_count, r.last_used_at {_FROM} WHERE {where} ORDER BY {ordering} "
            "LIMIT ? OFFSET ?",
            (*parameters, limit if order != "ids" else len(ids or ()), offset if order != "ids" else 0),
        ).fetchall()
        found = [_record_dict(row) for row in rows]
        if order == "ids" and ids is not None:
            position = {record_id: index for index, record_id in enumerate(ids)}
            found.sort(key=lambda item: position.get(item["id"], len(position)))
            found = found[offset:offset + limit]
        return found, total

    def record_details(self, record_id: str) -> dict[str, Any] | None:
        """One memory with its use: the counts behind "used N times", split by briefing and recall."""

        row = self._connection.execute(
            f"SELECT {_COLUMNS}, r.recall_count, r.last_used_at {_FROM} WHERE r.id = ?", (record_id,),
        ).fetchone()
        if row is None:
            return None
        details = _record_dict(row)
        details["uses"] = {}
        for operation, count in [
            *self._connection.execute(
                "SELECT operation, COUNT(*) FROM usage WHERE result_ids LIKE ? GROUP BY operation",
                (f'%"{record_id}"%',),
            ).fetchall(),
            # Uses older than a year are kept only as these totals (``roll_up_usage``).
            *self._connection.execute(
                "SELECT operation, uses FROM usage_totals WHERE record_id = ?", (record_id,),
            ).fetchall(),
        ]:
            details["uses"][operation] = details["uses"].get(operation, 0) + int(count)
        details["replaced"] = [
            RecordRow.from_row(item).to_dict() for item in self._connection.execute(
                f"SELECT {_COLUMNS} {_FROM} WHERE r.superseded_by = ? ORDER BY r.updated_at DESC", (record_id,),
            ).fetchall()
        ]
        return details

    def project_list(self) -> list[dict[str, Any]]:
        """Every known project with its number of active memories, most memories first."""

        rows = self._connection.execute(
            "SELECT p.id, p.name, p.remote, p.last_seen_at, "
            "(SELECT COUNT(*) FROM records r WHERE r.project_id = p.id AND r.status = 'active') AS memories "
            "FROM projects p ORDER BY memories DESC, p.name COLLATE NOCASE",
        ).fetchall()
        return [dict(row) for row in rows]

    def answer_times(self, *, since: str) -> dict[str, list[int]]:
        """How long each search and briefing on this computer took since ``since``, in milliseconds, shortest
        first. Those logged before times were kept (0.26.2) are left out."""

        found: dict[str, list[int]] = {}
        for kind, raw in self._connection.execute(
                "SELECT kind, details FROM events WHERE kind IN ('recall', 'briefing') AND at >= ? "
                "AND details != '{}'", (since,)):
            try:
                taken = json.loads(raw).get("ms")
            except (ValueError, AttributeError):
                continue
            if isinstance(taken, int) and not isinstance(taken, bool):
                found.setdefault(kind, []).append(taken)
        return {kind: sorted(times) for kind, times in found.items()}

    def daily_additions(self, *, since: str, shift_minutes: int) -> list[tuple[str, str, int]]:
        """Memories added per local day since ``since``: (day, origin, count).

        ``shift_minutes`` moves UTC times to the viewer's local time. The origin
        is user, learner, import, or agent.
        """

        rows = self._connection.execute(
            "SELECT date(created_at, ?) AS day, CASE WHEN source_kind = 'user' THEN 'user' "
            "WHEN source_agent = 'learner' THEN 'learner' WHEN source_agent LIKE 'import:%' THEN 'import' "
            "ELSE 'agent' END AS origin, COUNT(*) FROM records WHERE created_at >= ? GROUP BY day, origin",
            (f"{shift_minutes:+d} minutes", since),
        ).fetchall()
        return [(row[0], row[1], int(row[2])) for row in rows]

    def daily_usage(self, *, since: str, shift_minutes: int) -> list[tuple[str, str, int, int]]:
        """Briefings and recalls per local day: (day, operation, count, count that returned something)."""

        rows = self._connection.execute(
            "SELECT date(at, ?) AS day, operation, COUNT(*), SUM(result_count > 0) FROM usage WHERE at >= ? "
            "GROUP BY day, operation",
            (f"{shift_minutes:+d} minutes", since),
        ).fetchall()
        return [(row[0], row[1], int(row[2]), int(row[3] or 0)) for row in rows]

    def usage_counts(self, *, since: str) -> dict[str, dict[str, int]]:
        """Briefings and recalls since ``since``, each with how many returned something."""

        return {
            row[0]: {"count": int(row[1]), "with_results": int(row[2] or 0)}
            for row in self._connection.execute(
                "SELECT operation, COUNT(*), SUM(result_count > 0) FROM usage WHERE at >= ? GROUP BY operation",
                (since,),
            ).fetchall()
        }

    def usage_summary(self, *, since: str) -> dict[str, Any]:
        """How KnowItAll2 has been used since ``since``, for measuring its value."""

        by_operation = self.usage_counts(since=since)
        top = [
            {"id": row[0], "count": int(row[1]), "text": row[2]}
            for row in self._connection.execute(
                "SELECT id, recall_count, text FROM records WHERE status = 'active' AND recall_count > 0 "
                "ORDER BY recall_count DESC, last_used_at DESC LIMIT 5"
            ).fetchall()
        ]
        never = int(self._connection.execute(
            "SELECT COUNT(*) FROM records WHERE status = 'active' AND recall_count = 0",
        ).fetchone()[0])
        sources = {
            str(row[0]): int(row[1])
            for row in self._connection.execute(
                "SELECT CASE WHEN source_kind = 'user' THEN 'user' ELSE COALESCE(source_agent, 'agent') END, COUNT(*) "
                "FROM records WHERE status = 'active' GROUP BY 1"
            ).fetchall()
        }
        return {"operations": by_operation, "top": top, "never_used": never, "sources": sources}

    def stats(self) -> dict[str, Any]:
        def grouped(sql: str) -> dict[str, int]:
            return {row[0]: int(row[1]) for row in self._connection.execute(sql).fetchall()}

        by_status = grouped("SELECT status, COUNT(*) FROM records GROUP BY status")
        return {
            "active": by_status.get("active", 0),
            "superseded": by_status.get("superseded", 0),
            "retired": by_status.get("retired", 0),
            "by_kind": grouped("SELECT kind, COUNT(*) FROM records WHERE status = 'active' GROUP BY kind"),
            "by_verification": grouped(
                "SELECT verification, COUNT(*) FROM records WHERE status = 'active' GROUP BY verification"
            ),
            "projects": int(self._connection.execute("SELECT COUNT(*) FROM projects").fetchone()[0]),
        }


_ORIGIN_FILTERS = {
    "user": "r.source_kind = 'user'",
    "learner": "r.source_kind != 'user' AND r.source_agent = 'learner'",
    "import": "r.source_kind != 'user' AND r.source_agent LIKE 'import:%'",
    "agent": "r.source_kind != 'user' AND COALESCE(r.source_agent, '') != 'learner' "
             "AND COALESCE(r.source_agent, '') NOT LIKE 'import:%'",
}
_BROWSE_ORDERS = {
    "recent": "COALESCE(r.confirmed_at, r.created_at) DESC, r.seq DESC",
    "changed": "r.updated_at DESC, r.seq DESC",
    "used": "r.recall_count DESC, r.last_used_at DESC, r.seq DESC",
    "oldest": "r.created_at ASC, r.seq ASC",
    "ids": "r.seq",
}


def _without(asset: str, record_id: str) -> str:
    """A system's Inventory record without the values that cite a memory; the others keep theirs."""

    def cut(value: Any) -> Any:
        cites = lambda item: isinstance(item, dict) and record_id in (item.get("cite") or [])  # noqa: E731
        if isinstance(value, dict):
            return {key: cut(item) for key, item in value.items() if not cites(item)}
        if isinstance(value, list):
            return [cut(item) for item in value if not cites(item)]
        return value

    try:
        left = json.dumps(cut(json.loads(asset)), ensure_ascii=False)
    except ValueError:
        return ""
    return "" if f'"{record_id}"' in left else left


def _observation_dict(row: sqlite3.Row) -> dict[str, Any]:
    found = dict(row)
    try:
        data = json.loads(found["data"])
    except ValueError:
        data = {}
    found["data"] = data if isinstance(data, dict) else {}
    return found


def _system_dict(row: sqlite3.Row) -> dict[str, Any]:
    found = {**dict(row), "aliases": json.loads(row["aliases"]), "gaps": json.loads(row["gaps"])}
    try:
        asset = json.loads(found.get("asset") or "null")
    except ValueError:
        asset = None
    found["asset"] = asset if isinstance(asset, dict) else None
    return found


def _record_dict(row: sqlite3.Row) -> dict[str, Any]:
    details = RecordRow.from_row(row).to_dict()
    details["subjects"] = list(details["subjects"])
    details["tags"] = list(details["tags"])
    details["recall_count"] = int(row["recall_count"])
    details["last_used_at"] = row["last_used_at"]
    return details


def _scope_filter(scope: str, project_id: str | None) -> tuple[str | None, tuple[Any, ...]]:
    """SQL for a recall scope; ``None`` means the scope cannot match anything."""

    if scope == "everywhere":
        return "1 = 1", ()
    if scope == "global":
        return "r.scope = 'global'", ()
    if scope == "project":
        if project_id is None:
            return None, ()
        return "r.scope = 'project' AND r.project_id = ?", (project_id,)
    if project_id is None:
        return "r.scope = 'global'", ()
    return "(r.scope = 'global' OR r.project_id = ?)", (project_id,)


def _kind_filter(
    scope: str, project_id: str | None, kinds: Sequence[str], exclude_kinds: Sequence[str],
) -> tuple[str | None, tuple[Any, ...]]:
    where, parameters = _scope_filter(scope, project_id)
    if where is None:
        return None, ()
    if kinds:
        where += f" AND r.kind IN ({', '.join('?' * len(kinds))})"
        parameters += tuple(kinds)
    if exclude_kinds:
        where += f" AND r.kind NOT IN ({', '.join('?' * len(exclude_kinds))})"
        parameters += tuple(exclude_kinds)
    return where, parameters
