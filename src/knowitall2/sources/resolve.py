"""What the identity resolver would do, without doing it (docs/source-identity-design.md, phase 1: shadow).

It reads what polls recorded (bindings, identifiers, relations, heartbeats) and the catalog's systems, and says,
deterministically and with reasons:

- **joins**: records of different sources that are one machine, on proof only: a strong identifier (serial,
  SMBIOS UUID) both sources report and no other record of either source holds; or a MAC address both sources saw
  on one interface carrying the same address in this poll, with both links mapped to the same network scope.
  Every join is checked across its whole group: two records of one source, a different strong identifier of the
  same type, incompatible forms (a VM and a physical host, a management interface and anything else) or a
  *not the same* assertion undo it, and the records stay apart as a conflict.
- **suggestions**: a machine whose names or addresses fit exactly one known system, or one record of another
  source, with that evidence: never joined, shown for a person or an agent to confirm (phase 2).
- **provisional** machines: every machine that is not a known system gets an id of its own, derived from its
  first binding, so a re-run makes the same one.
- **conflicts**: evidence that points two ways (a name that fits one record and a reported name another).
- **kept distinct**: software, services and projects whose aliases name a machine: they are not machines, and
  phase 2 proposes a *runs on* instead.

It writes nothing. ``knowitall2 source shadow`` prints it.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from ..store import Store
from . import evidence, identity

MACHINE_KINDS = ("device", "server")
SYSTEM_MACHINE_KINDS = ("server", "device")
NOT_MACHINES = ("software", "service", "project", "practice")
_MANAGEMENT = ("drac", "idrac", "ilo", "ipmi", "cimc", "imm", "xclarity", "bmc")
_VM_MODELS = ("vmware virtual platform", "vmware20", "vmware7", "vmware, inc.", "virtualbox", "kvm", "qemu",
              "hyper-v", "virtual machine")


def _form(observation: dict[str, Any]) -> str:
    """What kind of machine a record is, as far as its source says: vm, host, management, or unknown."""

    data = observation.get("data") or {}
    fields = {key: str(value).casefold() for key, value in (data.get("fields") or {}).items()}
    kind_text = fields.get("type", "")
    words = " ".join(fields.get(key, "") for key in ("os", "model", "type"))
    if any(word in words.split() or word in words for word in _MANAGEMENT):
        return "management"
    if kind_text.startswith("virtual machine") or any(model in fields.get("model", "") for model in _VM_MODELS):
        return "vm"
    if "esxi" in words or "hypervisor" in words or kind_text.endswith("host"):
        return "host"
    return "unknown"


def _compatible(first: str, second: str) -> bool:
    if "unknown" in (first, second):
        return "management" not in (first, second) or first == second
    return first == second


def _names(values: list[str]) -> set[str]:
    found = set()
    for value in values:
        found.add(value)
        short = value.split(".")[0]
        if len(short) >= 3:
            found.add(short)
    return found


class Record:
    __slots__ = ("binding", "observation", "link", "label", "name", "form", "strong", "reported", "pairs", "macs",
                 "names", "addresses", "stale", "site")

    def __init__(self, binding: dict[str, Any], observation: dict[str, Any], label: str) -> None:
        self.binding, self.observation, self.label = binding, observation, label
        self.link = binding["link_id"]
        self.name = observation["name"]
        self.form = _form(observation)
        # ``strong``: the strong ids that can prove a match (no clones). ``reported``: every strong id the record
        # reports now, clones included, which can only contradict one.
        self.strong: set[tuple[str, str]] = set()
        self.reported: set[tuple[str, str]] = set()
        self.pairs: set[tuple[str, str]] = set()
        self.macs: set[str] = set()
        self.names: set[str] = set()
        self.addresses: set[str] = set()
        self.stale = set((observation.get("data") or {}).get("unread") or [])
        self.site = str((observation.get("data") or {}).get("site") or "")

    @property
    def id(self) -> str:
        return self.binding["id"]

    def describe(self) -> str:
        return f"{self.name} ({self.label})"


def _system_id(binding: dict[str, Any]) -> str:
    """A provisional machine's id, from its first binding: a re-run, another computer or a restore makes the same."""

    seed = "\x1f".join(str(binding[key]) for key in ("link_id", "record_set", "native_key", "generation"))
    return "sys-" + hashlib.sha256(("machine\x1f" + seed).encode("utf-8")).hexdigest()[:12]


def _fresh(beat: dict[str, Any] | None, now: datetime) -> bool:
    """A link's evidence is current while its last complete poll is within twice its interval (and a few minutes)."""

    if not beat or not beat.get("complete_at"):
        return False
    try:
        then = datetime.strptime(beat["complete_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return (now - then).total_seconds() <= 2 * int(beat.get("interval_minutes") or 30) * 60 + 300


def resolve(store: Store, *, now: datetime | None = None) -> dict[str, Any]:
    """Everything is read in one snapshot, so a poll finishing meanwhile is seen whole or not at all."""

    with store.snapshot():
        return _resolve(store, now=now)


def _resolve(store: Store, *, now: datetime | None = None) -> dict[str, Any]:
    moment = now or datetime.now(timezone.utc)
    beats = {row["id"]: row for row in identity.heartbeats(store)}
    observations = {row["id"]: row for row in store.observations()}
    suspended = identity.suspended(store)
    unseen: set[str] = set()
    unread_sets: set[tuple[str, str]] = set()
    overflowing: set[str] = set()
    for link, beat in beats.items():
        covered = identity.coverage(beat)
        unseen |= set(covered.get("unseen") or [])
        if int(covered.get("unseen_count") or 0) > len(covered.get("unseen") or []):
            overflowing.add(link)
        try:
            failing = json.loads(beat.get("failing") or "[]")
        except ValueError:
            failing = []
        unread_sets |= {(link, part[4:]) for part in failing if isinstance(part, str) and part.startswith("set:")}
    records: dict[str, Record] = {}
    for binding in identity.bindings(store):
        observation = observations.get(binding["observation_id"])
        if binding["inactive_at"] or observation is None or observation["gone_at"]:
            continue
        # Kept but not seen by the last poll (a set not read whole, a changed plan): not current evidence.
        if (binding["observation_id"] in unseen or binding["link_id"] in overflowing
                or (binding["link_id"], binding["record_set"] or "devices") in unread_sets):
            continue
        kind = (observation.get("data") or {}).get("kind") or "device"
        if kind not in MACHINE_KINDS:
            continue
        label = (beats.get(binding["link_id"]) or {}).get("label") or binding["link_id"]
        records[binding["id"]] = Record(binding, observation, label)
    for row in identity.identifiers(store):
        record = records.get(row["binding_id"])
        if record is None or row["id"] in suspended:
            continue
        strength = evidence.TYPES.get(row["type"])
        if strength in (evidence.STRONG, evidence.MAC) and row["part"] and row["part"] in record.stale:
            continue   # from a part this poll could not read: not seen now
        if strength == evidence.STRONG:
            record.strong.add((row["type"], row["value"]))
        elif strength == evidence.MAC:
            if row["carried"]:
                record.pairs.add((row["value"], row["carried"]))
            else:
                record.macs.add(row["value"])
        elif row["type"] == "ip":
            record.addresses.add(row["value"])
        elif strength == evidence.WEAK:
            record.names |= _names([row["value"]])

    # Values two records of one source share are no one's identity (clones, an iDRAC sharing its host's tag). Every
    # record of the source counts as a holder, including one the last poll did not see or whose value is waiting
    # to be confirmed gone: a clone hidden by a filter or an unread part is still a clone.
    holding = {binding["id"]: binding["link_id"] for binding in identity.bindings(store)
               if binding["inactive_at"] is None and binding["observation_id"] in observations
               and not observations[binding["observation_id"]]["gone_at"]}
    holders: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for row in identity.identifiers(store):
        link = holding.get(row["binding_id"])
        if link is not None and evidence.TYPES.get(row["type"]) in (evidence.STRONG, evidence.MAC):
            holders[(link, "mac" if row["type"] == "mac" else row["type"], row["value"])].add(row["binding_id"])
    clones = {key for key, owners in holders.items() if len(owners) > 1}
    for record in records.values():
        record.reported = set(record.strong)
        record.strong = {(kind, value) for kind, value in record.strong if (record.link, kind, value) not in clones}
        record.pairs = {(mac, ip) for mac, ip in record.pairs if (record.link, "mac", mac) not in clones}

    def scope(link: str) -> str:
        return str((beats.get(link) or {}).get("scope") or "")

    def reviewed(link: str) -> bool:
        beat = beats.get(link) or {}
        return bool(beat.get("reviewed")) and beat.get("reviewed") == beat.get("revision")

    # Proof between records of two sources.
    edges: dict[tuple[str, str], list[str]] = defaultdict(list)
    downgraded: dict[tuple[str, str], list[str]] = defaultdict(list)
    by_strong: dict[tuple[str, str], list[Record]] = defaultdict(list)
    by_pair: dict[tuple[str, str], list[Record]] = defaultdict(list)
    for record in sorted(records.values(), key=lambda entry: entry.id):
        for value in record.strong:
            by_strong[value].append(record)
        for value in record.pairs:
            by_pair[value].append(record)

    def link_pair(found: list[Record], reason: str) -> None:
        per_link: dict[str, list[Record]] = defaultdict(list)
        for record in found:
            per_link[record.link].append(record)
        links = sorted(per_link)
        for index, first_link in enumerate(links):
            for second_link in links[index + 1:]:
                if len(per_link[first_link]) != 1 or len(per_link[second_link]) != 1:
                    continue
                first, second = per_link[first_link][0], per_link[second_link][0]
                key = tuple(sorted((first.id, second.id)))
                if not (reviewed(first.link) and reviewed(second.link)):
                    downgraded[key].append(reason + " (a source's identifiers are not reviewed yet)")
                elif not (scope(first.link) and scope(first.link) == scope(second.link)):
                    downgraded[key].append(reason + " (the two sources are not mapped to one network scope)")
                elif first.site != second.site:
                    downgraded[key].append(reason + f" (sites differ: {first.site or 'none'}, {second.site or 'none'})")
                elif not (_fresh(beats.get(first.link), moment) and _fresh(beats.get(second.link), moment)):
                    downgraded[key].append(reason + " (a source has not completed a poll recently)")
                else:
                    edges[key].append(reason)

    for (kind, value), found in sorted(by_strong.items()):
        link_pair(found, f"{'serial' if kind == 'serial' else 'SMBIOS UUID'} {value}")
    for (mac, ip), found in sorted(by_pair.items()):
        link_pair(found, f"MAC {mac} carrying {ip} in both sources")

    # Groups, checked whole.
    parent = {record_id: record_id for record_id in records}

    def root(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for first, second in sorted(edges):
        parent[root(first)] = root(second)
    groups: dict[str, list[Record]] = defaultdict(list)
    for record_id in sorted(records):
        groups[root(record_id)].append(records[record_id])
    assertions = [row for row in _assertions(store) if row["withdrawn_at"] is None]
    apart = {tuple(sorted((row["subject"], row["object"]))) for row in assertions if row["kind"] == "not_same_as"}
    joins, conflicts, machines = [], [], []
    for members in sorted(groups.values(), key=lambda found: found[0].id):
        problem = _group_problem(members, apart)
        if problem and len(members) > 1:
            conflicts.append({"records": sorted(member.describe() for member in members), "reason": problem})
            machines.extend([member] for member in members)
            continue
        if len(members) > 1:
            reasons = sorted({reason for (first, second), found in edges.items()
                              for reason in found if first in {m.id for m in members}})
            joins.append({"records": sorted(member.describe() for member in members), "because": reasons})
        machines.append(members)

    # Machines against what the catalog knows.
    systems = store.systems_list()
    suggestions, distinct, provisional = [], [], []
    fitted: list[tuple[list[Record], list[tuple[dict[str, Any], list[str]]], list[tuple[dict[str, Any], list[str]]]]] = []
    fitted_by: dict[str, int] = defaultdict(int)
    for members in sorted(machines, key=lambda found: found[0].id):
        names = set().union(*(member.names for member in members))
        addresses = set().union(*(member.addresses for member in members))
        fits, others = [], []
        for system in systems:
            own = {evidence.name(value) or "" for value in (system["name"], *system["aliases"])}
            own = _names([value for value in own if value])
            own_addresses = {evidence.address(value) for value in system["aliases"]} - {None}
            matched = sorted((names & own) | (addresses & own_addresses))
            if not matched:
                continue
            if system["kind"] in SYSTEM_MACHINE_KINDS:
                fits.append((system, matched))
                fitted_by[system["id"]] += 1
            elif system["kind"] in NOT_MACHINES:
                others.append((system, matched))
        fitted.append((members, fits, others))
    for members, fits, others in fitted:
        first = min(members, key=lambda member: (member.binding["first_seen_at"], member.id))
        machine = {"records": sorted(member.describe() for member in members), "id": _system_id(first.binding)}
        # Every machine gets its own provisional system; a known system it fits is only suggested (phase 2 asks).
        provisional.append(machine)
        if len(fits) == 1 and fitted_by[fits[0][0]["id"]] == 1:
            system, matched = fits[0]
            suggestions.append({**machine, "system": system["name"], "system_kind": system["kind"],
                                "evidence": matched})
        elif fits:
            shared = [system["name"] for system, _ in fits if fitted_by[system["id"]] > 1]
            conflicts.append({"records": machine["records"], "reason": (
                "its names or addresses fit " + ", ".join(sorted(system["name"] for system, _ in fits))
                + (f"; {', '.join(sorted(shared))} also fits other machines" if shared else ""))})
        for system, matched in others:
            distinct.append({"records": machine["records"], "system": system["name"], "system_kind": system["kind"],
                             "evidence": matched})

    # Records of two sources that only names or addresses tie together: suggestions, or conflicts when they point
    # two ways (one name fits one record, a reported name another).
    machine_of = {member.id: index for index, members in enumerate(machines) for member in members}
    candidates: dict[int, dict[int, set[str]]] = {}
    for index, members in enumerate(machines):
        found: dict[int, set[str]] = defaultdict(set)
        for member in members:
            for other in records.values():
                if other.link in {mine.link for mine in members} or machine_of[other.id] == index:
                    continue
                if not _compatible(member.form, other.form):
                    continue
                # A MAC both sources see on this one machine (not shared by another record of either source)
                # supports a suggestion; it joins only with the address the interface carries (``edges``).
                macs = (member.macs | {mac for mac, _ in member.pairs}) & (other.macs | {mac for mac, _ in other.pairs})
                shared = (member.names & other.names) | (member.addresses & other.addresses) | {
                    f"MAC {mac}" for mac in macs
                    if (member.link, "mac", mac) not in clones and (other.link, "mac", mac) not in clones}
                if shared:
                    found[machine_of[other.id]] |= shared
        candidates[index] = found
    for index, found in sorted(candidates.items()):
        if len(found) > 1:
            conflicts.append({"records": sorted(member.describe() for member in machines[index]),
                              "reason": "its names or addresses fit " + "; ".join(sorted(
                                  " + ".join(sorted(other.describe() for other in machines[other_index]))
                                  + f" ({', '.join(sorted(shared))})" for other_index, shared in found.items()))})
        elif len(found) == 1:
            (other_index, shared), = found.items()
            # Only when each fits the other and nothing else, and once for the pair.
            if other_index > index and set(candidates.get(other_index, {})) == {index}:
                ids = {member.id for member in machines[index]} | {member.id for member in machines[other_index]}
                suggestions.append({"records": sorted(member.describe() for member in machines[index]),
                                    "with": sorted(other.describe() for other in machines[other_index]),
                                    "evidence": sorted(shared) + sorted(
                                        reason for key, reasons in downgraded.items()
                                        for reason in reasons if set(key) <= ids)})
    linked = {member.link for members in machines for member in members}
    return {
        "joins": joins, "suggestions": suggestions, "provisional": provisional, "conflicts": conflicts,
        "kept_distinct": distinct,
        "counts": {"records": len(records), "machines": len(machines), "joins": len(joins),
                   "suggestions": len(suggestions), "provisional": len(provisional), "conflicts": len(conflicts),
                   "links": len(linked)},
    }


def _group_problem(members: list[Record], apart: set[tuple[str, str]]) -> str:
    links = [member.link for member in members]
    if len(set(links)) != len(links):
        return "two records of one source would be one machine"
    for index, first in enumerate(members):
        for second in members[index + 1:]:
            if not _compatible(first.form, second.form):
                return f"{first.describe()} is a {first.form} and {second.describe()} a {second.form}"
            if tuple(sorted((first.id, second.id))) in apart:
                return f"{first.describe()} and {second.describe()} were said not to be the same"
            # A clone cannot prove a match, but a value a record reports still says what it is not.
            for kind in identity.STRONG_TYPES:
                mine = {value for found, value in first.reported if found == kind}
                theirs = {value for found, value in second.reported if found == kind}
                if mine and theirs and not mine & theirs:
                    return f"different {kind.replace('_', ' ')}s: {', '.join(sorted(mine))} and " \
                           f"{', '.join(sorted(theirs))}"
    return ""


def _assertions(store: Store) -> list[dict[str, Any]]:
    cursor = store.connection.execute("SELECT * FROM assertions ORDER BY id")
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def describe(found: dict[str, Any]) -> str:
    """The shadow report in plain words."""

    counts = found["counts"]
    lines = [f"{counts['records']} machine records from {counts['links']} sources would make {counts['machines']} "
             f"machines: {counts['joins']} joined from two sources, {counts['suggestions']} suggested matches, "
             f"{counts['conflicts']} conflicts. Nothing was changed."]
    sections = (
        ("Would join (proof in both sources)", found["joins"],
         lambda item: f"{' + '.join(item['records'])}: {'; '.join(item['because'])}"),
        ("Would suggest (to confirm; never joined automatically)", found["suggestions"],
         lambda item: f"{' + '.join(item['records'])} -> "
                      + (f"{item['system']} ({item['system_kind']})" if "system" in item
                         else " + ".join(item["with"])) + f": {', '.join(item['evidence'])}"),
        ("Conflicts (kept apart)", found["conflicts"], lambda item: f"{' + '.join(item['records'])}: {item['reason']}"),
        ("Kept distinct (not machines; phase 2 proposes runs on)", found["kept_distinct"],
         lambda item: f"{item['system']} ({item['system_kind']}) names {' + '.join(item['records'])}: "
                      f"{', '.join(item['evidence'])}"),
        ("Each machine's own id (provisional until phase 2)", found["provisional"],
         lambda item: f"{' + '.join(item['records'])} as {item['id']}"),
    )
    for title, items, render in sections:
        if items:
            lines.append("")
            lines.append(f"{title} ({len(items)}):")
            lines.extend(f"- {render(item)}" for item in items)
    return "\n".join(lines)


def as_json(found: dict[str, Any]) -> str:
    return json.dumps(found, indent=1, ensure_ascii=False)
