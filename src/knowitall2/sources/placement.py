"""Which machine software or a service runs on (docs/source-identity-design.md, "Model": relations; phase 2).

Placement is never taken from a name or an address coinciding. It comes from a typed source relation (a VM on its
host, which the server writes from vCenter), from a confirmation, or from cited evidence an agent has checked. This
module handles the last two for software and services:

- **Candidates.** A software or service record whose Inventory field *Runs on* (filled from memories, with the
  memories it cites) names a machine first, where at least one of those cited memories names that machine too.
  The machine is one linked sources report, or a server or device agents' memories know.
- **Checks.** Each candidate becomes an optional, look-only agent request (task kind ``runs_on``): "does Frigate run
  on nvr01?". A certain answer becomes an assertion (``runs_on`` or ``not_runs_on``, from the software to the
  machine), which every computer reads. A few are open at a time; one is asked again only when its evidence changes;
  one nobody answered in a month is given up. The owner is never asked (the owner, 2026-12-15: "if I have to
  consolidate by hand it wont get done").
- **Placement** (``placed``): what each software runs on, and what runs on each machine, from those assertions.

Older computers ignore these assertion kinds: they read only *same as* and *not the same as*.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from ..secrets import redact
from ..store import Store, scrub
from . import identity

KIND = "runs_on"
ASSERTIONS = ("runs_on", "not_runs_on")
CHOICES = ("runs_on", "does_not_run_on")
PLACED_KINDS = ("software", "service")
MACHINE_KINDS = ("server", "device")
MAX_OPEN = 2
GIVE_UP_DAYS = 30
MIN_NAME = 3


class PlacementError(ValueError):
    """A placement that cannot be recorded (unknown side, or sides of the wrong kind)."""


# --- Machines and their names ---


def _targets(store: Store, resolution: Any) -> list[dict[str, Any]]:
    """Every machine software could run on, with the names it goes by: machines linked sources report (one per
    machine, however many records), then servers and devices only agents' memories know.

    ``side`` is what an assertion stores for it. For a machine sources report it is a record's binding, one
    generation of one record, even when the machine is attached to a known system: a machine replaced under the
    same name is a new generation and does not inherit what was checked about the old one. ``sides`` are every id
    an earlier assertion may have used for it (its current bindings, and the known system it is attached to)."""

    found: list[dict[str, Any]] = []
    attached: set[str] = set()
    for machine in resolution.machines:
        names = {name for member in machine.members for name in (member.full | member.names)}
        sides = {member.id for member in machine.members}
        if machine.system is not None:
            attached.add(machine.system["id"])
            names |= {machine.system["name"], *machine.system["aliases"]}
            sides.add(machine.system["id"])
        found.append({"id": machine.id, "side": min(member.id for member in machine.members), "sides": sides,
                      "name": machine.system["name"] if machine.system
                      else min((member.name for member in machine.members), key=len), "names": names})
    for system in store.systems_list():
        if system["kind"] in MACHINE_KINDS and system["id"] not in attached:
            found.append({"id": system["id"], "side": system["id"], "sides": {system["id"]}, "name": system["name"],
                          "names": {system["name"], *system["aliases"]}})
    for target in found:
        target["names"] = {name for name in target["names"] if len(name) >= MIN_NAME and not _address(name)}
    return found


def _address(value: str) -> bool:
    return bool(re.fullmatch(r"\s*(\d{1,3}(\.\d{1,3}){3}|[0-9a-fA-F]*:[0-9a-fA-F:]+)\s*", value))


def _first_at(text: str, names: set[str]) -> int | None:
    """Where a name first appears in ``text`` as a whole name (not inside a longer name or a path)."""

    folded = text.casefold()
    best = None
    for name in names:
        match = re.search(r"(?<![\w./\\-])" + re.escape(name.casefold()) + r"(?![\w-]|[./\\]\w)", folded)
        if match and (best is None or match.start() < best):
            best = match.start()
    return best


def first_target(text: str, targets: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The machine ``text`` names first ("nvr01 VM on ESXi host host01": nvr01); none when two
    machines are named at the same place. Every view uses this, so they agree on which machine a note means."""

    placed = sorted((at, target["id"], target) for target in targets
                    if (at := _first_at(text, target["names"])) is not None)
    if not placed or (len(placed) > 1 and placed[0][0] == placed[1][0]):
        return None
    return placed[0][2]


def targets(store: Store, resolution: Any) -> list[dict[str, Any]]:
    return _targets(store, resolution)


def runs_on_field(system: dict[str, Any]) -> dict[str, Any]:
    """A record's *Runs on* field, as filled from memories (value and the memories it cites)."""

    try:
        asset = system["asset"] if isinstance(system["asset"], dict) else json.loads(system["asset"] or "{}")
        return (asset.get("fields") or {}).get("runs_on") or {}
    except (TypeError, ValueError, AttributeError, KeyError):
        return {}


# --- Candidates ---


def candidates(store: Store, resolution: Any) -> list[dict[str, Any]]:
    """What software and services may run on, from their cited *Runs on* field, not yet settled by an assertion."""

    machines = _targets(store, resolution)
    decided = decisions(store, resolution)
    found = []
    for system in store.systems_list():
        if system["kind"] not in PLACED_KINDS or not system.get("asset"):
            continue
        field = runs_on_field(system)
        value = str(field.get("value") or "")
        cites = [str(item) for item in field.get("cite") or [] if str(item).startswith("k-")][:4]
        if not value or not cites:
            continue
        target = first_target(value, machines)
        if target is None or (system["id"], target["id"]) in decided:
            continue   # no single machine named first, or already said about this machine under any of its ids
        cited = [record for record in (store.get(item) for item in cites)
                 if record is not None and record.status == "active" and _first_at(record.text, target["names"]) is not None]
        if not cited:
            continue   # the field's memories do not name the machine: nothing to check it against
        fingerprint = hashlib.sha256(json.dumps(
            [system["id"], target["side"], value, sorted(record.id for record in cited)]).encode("utf-8")).hexdigest()[:12]
        found.append({"software": {"id": system["id"], "name": system["name"], "kind": system["kind"]},
                      "machine": {"id": target["id"], "side": target["side"], "name": target["name"]},
                      "value": value, "cites": [record.id for record in cited],
                      "quotes": [record.text[:200] for record in cited[:2]], "fingerprint": fingerprint})
    return found


# --- Assertions ---


def _rows(store: Store) -> list[dict[str, Any]]:
    cursor = store.connection.execute(
        "SELECT * FROM assertions WHERE withdrawn_at IS NULL AND kind IN ('runs_on', 'not_runs_on') "
        "ORDER BY created_at, id")
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def effective(store: Store) -> dict[tuple[str, str], dict[str, Any]]:
    """The newest *runs on* or *does not run on* for each (software, id it was said about)."""

    return {(row["subject"], row["object"]): row for row in _rows(store)}


def _machine_key(store: Store, resolution: Any, host: str) -> str | None:
    """The machine an assertion's id means now: the machine sources report (by any of its current records, or the
    known system it is attached to), or a server or device only memories know. None for a record of a machine
    that was since replaced: new hardware does not inherit what was said about the old."""

    known = store.system(host) if host.startswith("sys-") else None
    if known is not None:
        # Said about a server or device only memories knew. It holds while that is so; once a linked source reports
        # the machine, what was checked is checked again against the record, so it can never carry over to
        # hardware that later replaces it under the same name.
        if known["kind"] not in MACHINE_KINDS or resolution.for_system(host) is not None:
            return None
        return known["id"]
    machine = resolution.machine(host)
    return machine.id if machine is not None else None


def decisions(store: Store, resolution: Any) -> dict[tuple[str, str], dict[str, Any]]:
    """The newest assertion for each (software, machine as it is now), whichever of the machine's ids it used."""

    found: dict[tuple[str, str], dict[str, Any]] = {}
    for row in _rows(store):   # oldest first: a newer one replaces it
        key = _machine_key(store, resolution, row["object"])
        if key is not None:
            found[(row["subject"], key)] = row
    return found


def say(store: Store, kind: str, software: str, machine: str, *, by: str, reason: str = "",
        evidence: list[str] | None = None, now: str) -> dict[str, Any]:
    """Record that software runs (``runs_on``) or does not run (``not_runs_on``) on a machine, replacing what was
    said about the same two before under any of the machine's ids. A machine sources report is stored as one of
    its current records, so it never carries over to a machine that replaces it."""

    from . import assertions, resolve

    if kind not in ASSERTIONS:
        raise PlacementError(f"kind must be one of {', '.join(ASSERTIONS)}.")
    placed = store.system((software or "").strip().strip("[]"))
    if placed is None or placed["kind"] not in PLACED_KINDS:
        raise PlacementError(f"{software!r} is not known software or a service.")
    try:
        host = assertions.side(store, machine)
    except assertions.AssertionError_ as exc:
        raise PlacementError(str(exc)) from None
    known = store.system(host) if host.startswith("sys-") else None
    if known is not None and known["kind"] not in MACHINE_KINDS:
        raise PlacementError(f"{known['name']} is {known['kind']}, not a machine.")
    reason = redact(" ".join(str(reason or "").split()))[:600]
    seen = [redact(" ".join(str(item).split()))[:300] for item in (evidence or []) if str(item).strip()][:6]
    with store.transaction():
        resolution = resolve.work(store)
        found = resolution.machine(host)
        if found is not None:
            host = min(member.id for member in found.members)
        key = _machine_key(store, resolution, host)
        if key is None:
            raise PlacementError(f"{machine!r} is not a machine KnowItAll2 knows now.")
        row = {"id": "as-" + uuid.uuid4().hex[:12], "kind": kind, "subject": placed["id"], "object": host,
               "by_whom": scrub(by or "someone")[:80], "reason": scrub(reason), "evidence": json.dumps(seen),
               "created_at": now, "withdrawn_at": None, "updated_at": now}
        for earlier in _rows(store):
            if earlier["subject"] == placed["id"] and (
                    earlier["object"] == host or _machine_key(store, resolution, earlier["object"]) == key):
                store.connection.execute("UPDATE assertions SET withdrawn_at = ?, updated_at = ? WHERE id = ?",
                                         (now, now, earlier["id"]))
        identity._upsert(store, "assertions", row)
    return row


def placed(store: Store, resolution: Any) -> dict[str, list[dict[str, Any]]]:
    """From the assertions: for each software or service id, the machines it runs on (``on:<id>``), and for each
    machine id (known system or provisional), what runs on it (``here:<id>``), each with who said so; and what was
    said not to run there (``not:<machine id>``: software ids; ``off:<software id>``: machine ids), so no view
    shows a note saying otherwise as if it held."""

    names = {target["id"]: target["name"] for target in _targets(store, resolution)}
    found: dict[str, list[dict[str, Any]]] = {}
    for (software, key), row in decisions(store, resolution).items():
        system = store.system(software)
        if system is None or key not in names:
            continue
        if row["kind"] != "runs_on":
            found.setdefault(f"not:{key}", []).append({"id": software})
            found.setdefault(f"off:{software}", []).append({"id": key, "name": names[key]})
            continue
        said = f"checked by {row['by_whom']}" + (f": {row['reason']}" if row["reason"] else "")
        found.setdefault(f"on:{software}", []).append({"id": key, "name": names[key], "summary": said})
        found.setdefault(f"here:{key}", []).append({"id": software, "name": system["name"], "summary": said})
    return found


# --- Agent checks ---


def _facet(candidate: dict[str, Any]) -> str:
    return f"{candidate['fingerprint']}|{candidate['software']['id']}|{candidate['machine']['side']}"


def _parse(value: str) -> datetime:
    return datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")


def keep_up(memory: Any, *, now: str | None = None) -> dict[str, int]:
    """Open checks for placements to confirm, close those no longer needed, give up month-old ones. Runs in upkeep
    beside the machine checks; it makes no model call."""

    from ..review import BROAD_OFFERS, ask_placement
    from . import resolve

    store: Store = memory.store
    moment = now or memory.now()
    counts = {"placement checks asked": 0, "placement checks no longer needed": 0, "placement checks given up": 0}
    try:
        wanted = {_facet(item): item for item in candidates(store, resolve.view(store))}
    except Exception:   # a resolver problem never stops upkeep
        return counts
    asked = {task["facet"] for task in store.tasks(status=None, kind=KIND)}
    still_open = 0
    for task in store.tasks(status="open", kind=KIND):
        if task["facet"] not in wanted:
            store.update_task(task["id"], status="done", result="no longer needed", now=moment)
            counts["placement checks no longer needed"] += 1
        elif _parse(moment) - _parse(task["created_at"]) > timedelta(days=GIVE_UP_DAYS):
            store.update_task(task["id"], status="given_up", now=moment)
            counts["placement checks given up"] += 1
        elif task["offered"] < BROAD_OFFERS:
            still_open += 1   # one no briefing shows any more keeps no other from being asked
    for facet, candidate in sorted(wanted.items()):
        if still_open >= MAX_OPEN:
            break
        if facet in asked:
            continue   # asked before with the same evidence: asked again only when it changes
        ask_placement(memory, candidate, facet)
        still_open += 1
        counts["placement checks asked"] += 1
    return counts


def settle(memory: Any, task: dict[str, Any], *, choice: str, found: str, certain: bool) -> str:
    """An agent's answer to a placement check."""

    from . import resolve

    if choice not in CHOICES:
        return ("For this request, choice is runs_on (it runs on that machine) or does_not_run_on; nothing was "
                "recorded.")
    parts = str(task.get("facet") or "").split("|")
    now = memory.now()
    with memory.store.transaction():
        latest = memory.store.task(task["id"])
        if latest is None or latest["status"] != "open":
            return "That check was already closed. Thanks."
        # Checked again inside the write, from the records as they are now: an answer about evidence that changed
        # since it was asked is not applied, and a fresh check is asked with what is known now.
        current = {_facet(item) for item in candidates(memory.store, resolve.work(memory.store))}
        if len(parts) != 3 or task["facet"] not in current:
            memory.store.update_task(task["id"], status="done", result="no longer applies", now=now)
            return ("What KnowItAll2 knows about that software or machine changed since this was asked, so nothing "
                    "was recorded. Thanks.")
        if not (certain and found):
            memory.store.update_task(task["id"], now=now,
                                     result=f"{memory.agent or 'an agent'} could not tell: {found}"[:600])
            return "Thanks. Your note is kept; nothing is recorded and the check stays open."
        try:
            row = say(memory.store, "runs_on" if choice == "runs_on" else "not_runs_on", parts[1], parts[2],
                      by=memory.agent or "an agent", reason=found, evidence=[found], now=now)
        except PlacementError:
            memory.store.update_task(task["id"], status="done", result="no longer needed", now=now)
            return "Those records changed since, so nothing was needed. Thanks."
        memory.store.update_task(task["id"], status="done", result=row["id"], now=now)
    said = "runs on that machine" if choice == "runs_on" else "does not run on that machine"
    return f"Recorded: it {said} ({row['id']}). Every computer's Inventory shows it from its next sync. Thanks."
