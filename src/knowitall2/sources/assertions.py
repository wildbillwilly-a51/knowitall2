"""What a person or an agent says about two records of linked sources: the same machine, or not
(docs/source-identity-design.md, "Joining" and "Nobody has to sort records by hand").

An assertion names two sides, each a source binding (one generation of one record of one link) or a known system
(from agents' memories). It is synced like a memory, so every computer's resolver reads it, and it always wins over
evidence: the resolver never joins what was said not to be the same, and always joins what was said to be. For one
pair only the newest assertion counts; saying the opposite later replaces it, and nothing is ever deleted.

Nobody is asked to do this. Agents answer the checks the resolver leaves (``checks``) when they can look; the owner may
use the Inventory's buttons when they want to, and nothing waits on them.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from ..secrets import redact
from ..store import Store, scrub
from . import identity

KINDS = ("same_as", "not_same_as")


class AssertionError_(ValueError):
    """An assertion that cannot be recorded (unknown side, or a side that is not a machine)."""


def side(store: Store, value: str) -> str:
    """The id an assertion stores for what a person or agent named: a binding id as it is, the current binding of
    an observation (obs-...), or a known system's id."""

    value = (value or "").strip().strip("[]")
    if value.startswith("sb-"):
        if store.connection.execute("SELECT 1 FROM source_bindings WHERE id = ?", (value,)).fetchone():
            return value
    elif value.startswith("obs-"):
        row = store.connection.execute(
            "SELECT id FROM source_bindings WHERE observation_id = ? AND inactive_at IS NULL "
            "ORDER BY generation DESC LIMIT 1", (value,)).fetchone()
        if row:
            return row[0]
    elif value.startswith("sys-"):
        if store.system(value) is not None:
            return value
        # A machine only sources know, by its provisional id: its first record stands for it.
        from . import resolve

        machine = resolve.view(store).machine(value)
        if machine is not None:
            return machine.members[0].id
    raise AssertionError_(f"{value!r} is not a record of a linked source or a known system.")


def say(store: Store, kind: str, first: str, second: str, *, by: str, reason: str = "",
        evidence: list[str] | None = None, now: str) -> dict[str, Any]:
    """Record that two sides are (``same_as``) or are not (``not_same_as``) one machine, replacing what was said
    about the same pair before."""

    if kind not in KINDS:
        raise AssertionError_(f"kind must be one of {', '.join(KINDS)}.")
    subject, obj = sorted((side(store, first), side(store, second)))
    if subject == obj:
        raise AssertionError_("Both sides are the same record.")
    if subject.startswith("sys-") and obj.startswith("sys-"):
        raise AssertionError_("Two known systems are merged by agents' memories, not here.")
    for value in (subject, obj):
        known = store.system(value) if value.startswith("sys-") else None
        if known is not None and known["kind"] in ("software", "service", "project", "practice"):
            raise AssertionError_(f"{known['name']} is {known['kind']}, not a machine: what runs on a machine is "
                                  "never the same as it.")
    reason = redact(" ".join(str(reason or "").split()))[:600]
    seen = [redact(" ".join(str(item).split()))[:300] for item in (evidence or []) if str(item).strip()][:6]
    row = {"id": "as-" + uuid.uuid4().hex[:12], "kind": kind, "subject": subject, "object": obj,
           "by_whom": scrub(by or "someone")[:80], "reason": scrub(reason), "evidence": json.dumps(seen),
           "created_at": now, "withdrawn_at": None, "updated_at": now}
    with store.transaction():
        for earlier in store.connection.execute(
                "SELECT id FROM assertions WHERE withdrawn_at IS NULL AND kind IN ('same_as', 'not_same_as') "
                "AND ((subject = ? AND object = ?) OR (subject = ? AND object = ?))",
                (subject, obj, obj, subject)).fetchall():
            store.connection.execute("UPDATE assertions SET withdrawn_at = ?, updated_at = ? WHERE id = ?",
                                     (now, now, earlier[0]))
        identity._upsert(store, "assertions", row)
    from . import resolve

    resolve.forget_cached()
    return row


def apart_from_all(store: Store, member: str, others: list[str], *, by: str, reason: str, now: str) -> list[str]:
    """Say one record is not the same machine as each of the others it was put with (a row matched by name that a
    person or agent says is two machines)."""

    return [say(store, "not_same_as", member, other, by=by, reason=reason, now=now)["id"] for other in others
            if other != member]


def describe(row: dict[str, Any]) -> str:
    said = "is the same machine as" if row["kind"] == "same_as" else "is not the same machine as"
    return f"{row['subject']} {said} {row['object']} (by {row['by_whom']}{': ' + row['reason'] if row['reason'] else ''})"
