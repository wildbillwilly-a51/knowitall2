"""What a poll records about identity, beside each record's snapshot (docs/source-identity-design.md, phase 1).

For every record a source reports, its **binding** (link, record set, native key, generation), its typed
**identifiers**, the typed **relations** the source states (a host's VMs run on it), and, once per poll, the link's
**heartbeat**. Only the computer that polls a link writes these (the server, once links move there), so no other
computer can publish a stale identity decision. Nothing here decides that two records are one machine: that is
the resolver's (``resolve``), which only reads.

Rules that keep this cheap and honest:

- An unchanged poll changes nothing here but the heartbeat (one row a link).
- An identifier that appears is kept at once; one that disappears is gone only after two complete polls in a row
  agree (``source_pending``, kept on the polling computer only). Until then it is *suspended*: the resolver does
  not join on it. A part of the source that could not be read proves nothing either way.
- A native key that comes back with a different strong identifier of the same type (a VM deleted and re-created
  under the same name, replaced hardware under the same key) starts a new generation and binding; a MAC change
  alone never does.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..store import Store
from . import evidence

STRONG_TYPES = ("serial", "smbios_uuid")
PENDING_GONE = "gone:"


def _id(prefix: str, *parts: Any) -> str:
    return prefix + hashlib.sha256("\x1f".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:16]


def binding_id(link_id: str, record_set: str, key: str, generation: int) -> str:
    return _id("sb-", link_id, record_set, key, generation)


def identifier_id(binding: str, kind: str, value: str, carried: str) -> str:
    return _id("idf-", binding, kind, value, carried)


def relation_id(provenance: str, subject: str, kind: str, obj: str) -> str:
    return _id("rel-", provenance, subject, kind, obj)


def revision(plan: Any) -> str:
    """A plan's revision: the same plan always gives the same one."""

    return hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


# --- reading and writing the identity tables ---


def _rows(store: Store, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cursor = store.connection.execute(query, params)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _upsert(store: Store, table: str, row: dict[str, Any]) -> None:
    columns = list(row)
    updates = ", ".join(f"{column} = excluded.{column}" for column in columns if column != "id")
    store.connection.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))}) "
        f"ON CONFLICT (id) DO UPDATE SET {updates}", tuple(row[column] for column in columns))


def _changed(before: dict[str, Any] | None, after: dict[str, Any]) -> bool:
    return before is None or any(before.get(key) != value for key, value in after.items() if key != "updated_at")


def bindings(store: Store, link_id: str | None = None) -> list[dict[str, Any]]:
    if link_id is None:
        return _rows(store, "SELECT * FROM source_bindings ORDER BY id")
    return _rows(store, "SELECT * FROM source_bindings WHERE link_id = ? ORDER BY id", (link_id,))


def identifiers(store: Store, *, active: bool = True) -> list[dict[str, Any]]:
    return _rows(store, "SELECT * FROM identifiers" + (" WHERE gone_at IS NULL" if active else "") + " ORDER BY id")


def relations(store: Store, *, active: bool = True) -> list[dict[str, Any]]:
    return _rows(store, "SELECT * FROM relations" + (" WHERE ended_at IS NULL" if active else "") + " ORDER BY id")


def heartbeats(store: Store) -> list[dict[str, Any]]:
    return _rows(store, "SELECT * FROM source_links ORDER BY id")


def suspended(store: Store) -> set[str]:
    """Identifiers waiting for a second poll to confirm they are gone: never joined on meanwhile. Kept in the synced
    identifiers themselves, so every computer sees it."""

    return {row["id"] for row in _rows(store, "SELECT id FROM identifiers WHERE suspended_at IS NOT NULL "
                                              "AND gone_at IS NULL")}


def pending(store: Store, observation_id: str) -> dict[str, dict[str, Any]]:
    return {row["field"]: row for row in _rows(
        store, "SELECT * FROM source_pending WHERE observation_id = ?", (observation_id,))}


def set_pending(store: Store, observation_id: str, field: str, *, value: str, poll: int, plan: str, now: str) -> None:
    store.connection.execute(
        "INSERT INTO source_pending (observation_id, field, revision, value, poll, seen_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (observation_id, field) DO UPDATE SET revision = excluded.revision, "
        "value = excluded.value, poll = excluded.poll, seen_at = excluded.seen_at",
        (observation_id, field, plan, value, poll, now))


def drop_pending(store: Store, observation_id: str, field: str | None = None) -> None:
    if field is None:
        store.connection.execute("DELETE FROM source_pending WHERE observation_id = ?", (observation_id,))
    else:
        store.connection.execute("DELETE FROM source_pending WHERE observation_id = ? AND field = ?",
                                 (observation_id, field))


MAX_GAP_SECONDS = 3 * 60 * 60   # two polls more than this apart are not "in a row", whatever their numbers say


def confirmed(entry: dict[str, Any] | None, value: str, *, poll: int, plan: str, now: str = "",
              gap: float = MAX_GAP_SECONDS) -> bool:
    """Whether a pending value was seen by the poll attempt just before this one, under the same plan: two complete
    polls in a row. A failed attempt (it counts), a changed plan, a long gap (a database or volume put back from a
    backup) or a new generation (its pending rows are dropped) start the count again."""

    if entry is None or entry["value"] != value or entry["poll"] != poll - 1 or entry["revision"] != plan:
        return False
    if now and entry.get("seen_at"):
        from datetime import datetime

        try:
            then = datetime.strptime(entry["seen_at"], "%Y-%m-%dT%H:%M:%SZ")
            moment = datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return False
        if (moment - then).total_seconds() > gap:
            return False
    return True


# --- one poll ---


def record_binding(store: Store, link_id: str, record: dict[str, Any], observation_id: str, now: str,
                   *, available: list[dict[str, str]], plan: str = "") -> dict[str, Any]:
    """The record's current binding: the same one while its strong identifiers stay, a new generation when a
    strong identifier of a type it had is replaced by another value of that type."""

    record_set, key = str(record.get("set") or ""), str(record["key"])
    found = _rows(store, "SELECT * FROM source_bindings WHERE link_id = ? AND record_set = ? AND native_key = ? "
                         "ORDER BY generation DESC", (link_id, record_set, key))
    current = found[0] if found else None
    generation = 1
    replaced: dict[str, Any] | None = None
    if current is not None:
        generation = current["generation"]
        # Every strong identifier it ever had, gone ones too: a serial that went missing for two polls and came back
        # as another serial is still replaced hardware.
        before = {(row["type"], row["value"]) for row in _rows(
            store, "SELECT type, value FROM identifiers WHERE binding_id = ?", (current["id"],))}
        now_strong = {(entry["type"], entry["value"]) for entry in evidence.clean(available)
                      if entry["type"] in STRONG_TYPES}
        for kind in STRONG_TYPES:
            old = {value for found_kind, value in before if found_kind == kind}
            new = {value for found_kind, value in now_strong if found_kind == kind}
            if old and new and not old & new:
                generation += 1
                replaced = {**current, "inactive_at": now, "updated_at": now}
                _upsert(store, "source_bindings", replaced)
                drop_pending(store, observation_id)   # what waited belonged to the generation that ended
                break
    row = {"id": binding_id(link_id, record_set, key, generation), "link_id": link_id, "record_set": record_set,
           "native_key": key, "generation": generation, "revision": plan, "observation_id": observation_id,
           "inactive_at": None}
    existing = next((entry for entry in found if entry["id"] == row["id"]), None)
    if existing is None:
        _upsert(store, "source_bindings", {**row, "system_id": None, "decision": None, "reason": "",
                                           "first_seen_at": now, "updated_at": now})
        return {**row, "first_seen_at": now, "replaced": replaced}
    if _changed(existing, row):
        _upsert(store, "source_bindings", {**existing, **row, "updated_at": now})
    return {**existing, **row}


def record_identifiers(store: Store, binding: dict[str, Any], record: dict[str, Any], now: str, *, poll: int,
                       plan: str, new_generation: bool, gap: float = MAX_GAP_SECONDS) -> None:
    """Keep the binding's identifiers as the record reports them: new ones at once, missing ones only after a
    second poll agrees, and nothing from a part that could not be read."""

    unread = set((record.get("unavailable") or {}).keys())
    reported = {(entry["type"], entry["value"], entry.get("with", "")): entry
                for entry in evidence.clean(record.get("evidence") or [])
                if entry.get("part", "") not in unread}
    existing = {(row["type"], row["value"], row["carried"]): row for row in _rows(
        store, "SELECT * FROM identifiers WHERE binding_id = ? AND gone_at IS NULL", (binding["id"],))}
    waiting = pending(store, binding["observation_id"])
    for key, entry in reported.items():
        identifier = identifier_id(binding["id"], *key)
        if key not in existing:
            _upsert(store, "identifiers", {"id": identifier, "binding_id": binding["id"], "type": key[0],
                                           "value": key[1], "carried": key[2], "part": entry.get("part", ""),
                                           "first_seen_at": now, "suspended_at": None, "gone_at": None,
                                           "updated_at": now})
        elif existing[key].get("suspended_at"):
            resumed = {**existing[key], "suspended_at": None, "updated_at": now}
            if key[0] == "ip" or key[2]:
                # An address (or a MAC seen at one) that was missing from a poll and came back was not held without
                # a break: another machine may have had it meanwhile, so its holding starts again now.
                resumed["first_seen_at"] = now
            _upsert(store, "identifiers", resumed)
        if PENDING_GONE + identifier in waiting:
            drop_pending(store, binding["observation_id"], PENDING_GONE + identifier)
    for key, row in existing.items():
        if key in reported or row["part"] in unread:
            continue
        field = PENDING_GONE + row["id"]
        if new_generation or confirmed(waiting.get(field), "gone", poll=poll, plan=plan, now=now, gap=gap):
            _upsert(store, "identifiers", {**row, "gone_at": now, "updated_at": now})
            drop_pending(store, binding["observation_id"], field)
        else:
            set_pending(store, binding["observation_id"], field, value="gone", poll=poll, plan=plan, now=now)
            if not row.get("suspended_at"):
                _upsert(store, "identifiers", {**row, "suspended_at": now, "updated_at": now})


def record_relations(store: Store, link_id: str, records: list[dict[str, Any]],
                     binding_of: dict[tuple[str, str], str], now: str) -> None:
    """The relations the source states, between its own records by native key: kept while it states them, ended
    when a complete read of the part that states them no longer does."""

    provenance = f"source:{link_id}"
    stated: dict[str, dict[str, Any]] = {}
    unread: set[str] = set()
    for record in records:
        here = binding_of.get((str(record.get("set") or ""), str(record["key"])))
        if here is None:
            continue
        if record.get("unavailable"):
            unread.add(here)
        for relation in record.get("relations") or []:
            other = binding_of.get((str(relation.get("set") or ""), str(relation.get("key") or "")))
            if other is None or relation.get("type") not in ("runs_on", "part_of", "managed_by", "connected_to"):
                continue
            subject, obj = (other, here) if relation.get("direction") == "in" else (here, other)
            identifier = relation_id(provenance, subject, relation["type"], obj)
            stated[identifier] = {"id": identifier, "subject": subject, "type": relation["type"], "object": obj,
                                  "provenance": provenance}
    existing = {row["id"]: row for row in _rows(
        store, "SELECT * FROM relations WHERE provenance = ? AND ended_at IS NULL", (provenance,))}
    for identifier, row in stated.items():
        if identifier not in existing:
            _upsert(store, "relations", {**row, "first_seen_at": now, "ended_at": None, "updated_at": now})
    for identifier, row in existing.items():
        # Ended when a complete poll no longer states it; a record whose part could not be read proves nothing.
        if identifier not in stated and row["subject"] not in unread and row["object"] not in unread:
            _upsert(store, "relations", {**row, "ended_at": now, "updated_at": now})


def coverage_digest(store: Store, link_id: str) -> str:
    """A digest of what a link's last poll left current: its records not gone, its active bindings and their
    identifiers not gone. A computer that computes the same digest from its own copy holds exactly what the heartbeat
    covers (phase 2 trusts freshness only then). What is gone (a replaced machine's archive, a record no longer
    reported) is not covered by a poll, so a copy that still holds one the server lost (a restored backup) or that
    has not received one yet still matches once the current records agree."""

    digest = hashlib.sha256()
    # Bindings and identifiers count only through a record that is current: a record gone (or not held) keeps its
    # binding active, and must not count through it either.
    live = ("JOIN observations o ON o.id = b.observation_id AND o.origin = b.link_id AND o.gone_at IS NULL "
            "WHERE b.link_id = ? AND b.inactive_at IS NULL")
    for query in ("SELECT id, data FROM observations WHERE origin = ? AND gone_at IS NULL ORDER BY id",
                  f"SELECT b.id, b.revision, b.observation_id FROM source_bindings b {live} ORDER BY b.id",
                  "SELECT i.id, i.suspended_at FROM identifiers i JOIN source_bindings b ON b.id = i.binding_id "
                  f"{live} AND i.gone_at IS NULL ORDER BY i.id"):
        for row in store.connection.execute(query, (link_id,)):
            digest.update(json.dumps(list(row), ensure_ascii=False).encode("utf-8"))
            digest.update(b"\n")
    return digest.hexdigest()[:32]


def coverage(beat: dict[str, Any] | None) -> dict[str, Any]:
    """A heartbeat's coverage: record counts by set, and the records kept but not seen by that poll."""

    try:
        found = json.loads((beat or {}).get("coverage") or "{}")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def record_heartbeat(store: Store, item: dict[str, Any], *, label: str, plan: str, poll: int, now: str,
                     coverage: dict[str, Any], failing: list[str], error: str | None = None) -> None:
    """The link's heartbeat, written last in the poll's own transaction, so it never arrives ahead of the records
    it covers; on a failed poll only its error changes."""

    found = _rows(store, "SELECT * FROM source_links WHERE id = ?", (item["id"],))
    before = found[0] if found else None
    interval = int((item.get("plan") or {}).get("interval_minutes") or 30)
    # A built-in connector's identifiers are reviewed with its code; a recipe's only when the owner reviewed what
    # its plan reads as identifiers (``knowitall2 source review``), for that plan's revision.
    reviewed = plan if item["type"] != "http" else str(item.get("identifiers_reviewed") or "")
    if error is not None:
        if before is None:
            row = {"id": item["id"], "label": label, "kind": item["type"], "scope": str(item.get("scope") or ""),
                   "interval_minutes": interval, "revision": plan, "reviewed": reviewed, "poll": 0, "complete_at": None,
                   "coverage": "{}", "failing": "[]", "error": error[:500], "updated_at": now}
            _upsert(store, "source_links", row)
        elif before.get("error") != error[:500]:
            _upsert(store, "source_links", {**before, "error": error[:500], "updated_at": now})
        return
    row = {"id": item["id"], "label": label, "kind": item["type"], "scope": str(item.get("scope") or ""),
           "interval_minutes": interval, "revision": plan, "reviewed": reviewed, "poll": poll, "complete_at": now,
           "coverage": json.dumps(coverage, sort_keys=True), "coverage_digest": coverage_digest(store, item["id"]),
           "failing": json.dumps(sorted(set(failing))), "error": None, "updated_at": now}
    _upsert(store, "source_links", row)
