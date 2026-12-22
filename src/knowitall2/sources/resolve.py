"""Which records of linked sources are one machine, and which known system each machine is
(docs/source-identity-design.md).

Phase 1 ran this as a shadow report. From phase 2 it is what the Inventory list, search, each record and recall
read (``view``). Every computer works it out from the synced evidence (bindings, identifiers, heartbeats,
assertions and the catalog's systems), the same way, so it has no writer that could publish a stale decision and
nothing to keep in step. The only writes are *assertions*, by a person or an agent (``assertions``).

Nobody has to sort records by hand (the owner, 2026-12-15). In order:

- **Proof joins** records of different sources: a strong identifier (serial, SMBIOS UUID) both report and no other
  record of either source holds; a MAC address both saw on one interface carrying the same address; or a MAC one
  holds that a third system saw at the address the other one holds (a *sighting*: an ARP table, DHCP leases). The
  last values a source read count when a part cannot be read now (a VM that is off). Every join is checked across
  its whole group: two records of one source, a different strong identifier of the same type, incompatible forms
  or a *not the same* assertion keep the records apart.
- **Matching names** put two machines on one row when each one's names fit the other and nothing else, they share
  a name (not only an address), nothing contradicts and their addresses do not disagree. They are marked as
  matched by name, not proven, and an agent check or a *not the same* assertion can undo them.
- **Assertions** (*same as*, *not the same as*) by a person or agent always win over both.
- Each machine is then **attached** to the known system (from agents' memories) whose names fit it, when exactly
  one fits and that system fits no other machine; otherwise it keeps a provisional id derived from its first
  binding, so a re-run, another computer or a restore makes the same one.
- What is left, **suggestions** and **conflicts**, is harmless: the records stay separate rows, and agents are
  asked to check them (``checks``). Software and services whose aliases name a machine are kept distinct.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..store import Store
from . import evidence, identity

MACHINE_KINDS = ("device", "server")
SYSTEM_MACHINE_KINDS = ("server", "device")
NOT_MACHINES = ("software", "service", "project", "practice")
# Fallback word lists for a source that does not declare its records' form (``evidence.form``).
_MANAGEMENT = ("drac", "idrac", "ilo", "ipmi", "cimc", "imm", "xclarity", "bmc")
_VM_MODELS = ("vmware virtual platform", "vmware20", "vmware7", "vmware, inc.", "virtualbox", "kvm", "qemu",
              "hyper-v", "virtual machine")


def _form(observation: dict[str, Any]) -> str:
    """What form of machine a record is: what its source declares, else what its words suggest, else unknown."""

    data = observation.get("data") or {}
    if data.get("form") in evidence.FORMS:
        return data["form"]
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


_compatible = evidence.compatible_forms


def _names(values: list[str] | set[str]) -> set[str]:
    found = set()
    for value in values:
        found.add(value)
        short = value.split(".")[0]
        if len(short) >= 3:
            found.add(short)
    return found


class Record:
    __slots__ = ("binding", "observation", "link", "label", "name", "form", "strong", "reported", "pairs", "macs",
                 "full", "names", "addresses", "stale", "site", "current", "dated")

    def __init__(self, binding: dict[str, Any], observation: dict[str, Any], label: str) -> None:
        self.binding, self.observation, self.label = binding, observation, label
        self.link = binding["link_id"]
        self.name = observation["name"]
        self.form = _form(observation)
        # ``strong``: the strong ids that can prove a match (no clones). ``reported``: every strong id the record
        # reports, clones included, which can only contradict one.
        self.strong: set[tuple[str, str]] = set()
        self.reported: set[tuple[str, str]] = set()
        self.pairs: set[tuple[str, str]] = set()
        self.macs: set[str] = set()
        self.full: set[str] = set()      # names as reported
        self.names: set[str] = set()     # and their short forms
        self.addresses: set[str] = set()
        self.stale = set((observation.get("data") or {}).get("unread") or [])
        self.site = str((observation.get("data") or {}).get("site") or "")
        self.current = True              # seen by its link's last complete poll
        self.dated: set[tuple[str, str]] = set()   # values from a part its last poll could not read

    @property
    def id(self) -> str:
        return self.binding["id"]

    def describe(self) -> str:
        return f"{self.name} ({self.label})"

    def all_macs(self) -> set[str]:
        return self.macs | {mac for mac, _ in self.pairs}

    def all_addresses(self) -> set[str]:
        return self.addresses | {address for _, address in self.pairs}


@dataclass
class Machine:
    """One machine, as one or more records of linked sources, and the known system it is, if any."""

    members: list[Record]
    provisional: str = ""
    how: str = "one source"          # one source | proven | confirmed | name
    because: list[str] = field(default_factory=list)
    system: dict[str, Any] | None = None
    attached: str = ""               # "" | confirmed | name | address
    attach_because: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.system["id"] if self.system else self.provisional

    @property
    def links(self) -> set[str]:
        return {member.link for member in self.members}

    def records(self) -> list[str]:
        return sorted(member.describe() for member in self.members)


@dataclass
class Resolution:
    """What the resolver found: the machines, and the report of joins, matches, suggestions and conflicts."""

    machines: list[Machine]
    report: dict[str, Any]
    checks: list[dict[str, Any]]
    observation_machine: dict[str, Machine] = field(default_factory=dict)
    by_id: dict[str, Machine] = field(default_factory=dict)
    beats: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Proof between two records of different links, by their binding ids (sorted), only within a group of records
    # the resolver kept whole (a group it refused, as two of one source, gives none): each reason, such as a serial
    # or a MAC carrying an address in both sources. A reason read from a part its last poll could not read says so.
    proof: dict[tuple[str, str], list[str]] = field(default_factory=dict)

    def machine(self, any_id: str) -> Machine | None:
        """The machine a system id, provisional id (current or a member's own), observation or binding names."""

        return self.by_id.get(any_id) or self.observation_machine.get(any_id)

    def for_system(self, system_id: str) -> Machine | None:
        found = self.by_id.get(system_id)
        return found if found is not None and found.system is not None else None


def _system_id(binding: dict[str, Any]) -> str:
    """A provisional machine's id, from its first binding: a re-run, another computer or a restore makes the same."""

    seed = "\x1f".join(str(binding[key]) for key in ("link_id", "record_set", "native_key", "generation"))
    return "sys-" + hashlib.sha256(("machine\x1f" + seed).encode("utf-8")).hexdigest()[:12]


def fresh(beat: dict[str, Any] | None, now: datetime) -> bool:
    """A link's state values are current while its last complete poll is within twice its interval (and a few
    minutes); after that, what it last said about up or down is shown as unknown."""

    if not beat or not beat.get("complete_at"):
        return False
    try:
        then = datetime.strptime(beat["complete_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return (now - then).total_seconds() <= 2 * int(beat.get("interval_minutes") or 30) * 60 + 300


_fresh = fresh


def resolve(store: Store, *, now: datetime | None = None) -> dict[str, Any]:
    """The report (``knowitall2 source shadow``). Everything is read in one snapshot, so a poll finishing meanwhile
    is seen whole or not at all."""

    return work(store, now=now).report


def work(store: Store, *, now: datetime | None = None) -> Resolution:
    with store.snapshot():
        return _resolve(store, now=now)


def _mark(store: Store) -> str:
    """A digest of every row field the resolver reads, so any edit, even one that keeps a row's length and the
    newest timestamp (two polls in one second), changes it. Thousands of short rows: a few milliseconds."""

    digest = hashlib.sha256()
    for query in (
            "SELECT id, link_id, observation_id, generation, inactive_at, first_seen_at FROM source_bindings ORDER BY id",
            "SELECT id, binding_id, type, value, carried, part, first_seen_at, suspended_at, gone_at FROM identifiers "
            "ORDER BY id",
            "SELECT id, kind, subject, object, by_whom, reason, created_at, withdrawn_at FROM assertions ORDER BY id",
            "SELECT id, name, changed_at, gone_at, data FROM observations ORDER BY id",
            "SELECT id, label, scope, interval_minutes, revision, reviewed, complete_at, coverage, failing "
            "FROM source_links ORDER BY id",
            "SELECT id, name, kind, aliases FROM systems ORDER BY id"):
        for row in store.connection.execute(query):
            digest.update(json.dumps(list(row), ensure_ascii=False, default=str).encode("utf-8"))
        digest.update(b"\x1e")
    return digest.hexdigest()


_cache: dict[str, tuple[str, float, Resolution]] = {}
_cache_lock = threading.Lock()
CACHE_SECONDS = 60.0


def view(store: Store) -> Resolution:
    """The resolution the Inventory and recall read, worked out again only when what it reads changed (or after a
    minute, as a heartbeat's age matters only for links, never for joins)."""

    import time

    key = str(store.path)
    with store.snapshot():
        mark = _mark(store)
        with _cache_lock:
            found = _cache.get(key)
            if found is not None and found[0] == mark and time.monotonic() - found[1] < CACHE_SECONDS:
                return found[2]
        result = _resolve(store)
    with _cache_lock:
        _cache[key] = (mark, time.monotonic(), result)
    return result


def forget_cached() -> None:
    with _cache_lock:
        _cache.clear()


def assertions(store: Store) -> list[dict[str, Any]]:
    """Every assertion not withdrawn, newest last. For one pair, only the newest counts (``_effective``)."""

    cursor = store.connection.execute(
        "SELECT * FROM assertions WHERE withdrawn_at IS NULL ORDER BY created_at, id")
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


_assertions = assertions


def _effective(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """The newest *same as* or *not the same as* for each unordered pair."""

    found: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if row["kind"] in ("same_as", "not_same_as"):
            found[tuple(sorted((row["subject"], row["object"])))] = row
    return found


class _Sets:
    """Union-find over ids."""

    def __init__(self, ids) -> None:
        self.parent = {node: node for node in ids}

    def root(self, node: str) -> str:
        while self.parent[node] != node:
            self.parent[node] = self.parent[self.parent[node]]
            node = self.parent[node]
        return node

    def join(self, first: str, second: str) -> None:
        self.parent[self.root(first)] = self.root(second)


def _resolve(store: Store, *, now: datetime | None = None) -> Resolution:
    # Which records are one machine never depends on how recent a poll was: the last values a source read still
    # say what a machine is, so a source that stops answering for a while does not split every machine it reports.
    # A join that rests on such values says so ("from the last values read"); state shown as up or down does go
    # unknown (``fresh``).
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
    all_bindings = identity.bindings(store)
    holding = {binding["id"]: binding["link_id"] for binding in all_bindings
               if binding["inactive_at"] is None and binding["observation_id"] in observations
               and not observations[binding["observation_id"]]["gone_at"]}
    records: dict[str, Record] = {}
    for binding in all_bindings:
        if binding["id"] not in holding:
            continue
        observation = observations[binding["observation_id"]]
        kind = (observation.get("data") or {}).get("kind") or "device"
        if kind not in MACHINE_KINDS:
            continue
        label = (beats.get(binding["link_id"]) or {}).get("label") or binding["link_id"]
        record = Record(binding, observation, label)
        # Kept but not seen by the last poll (a set not read whole, a changed plan): its values are the last it
        # read, which still count, as a machine that is off still is that machine.
        record.current = not (binding["observation_id"] in unseen or binding["link_id"] in overflowing
                              or (binding["link_id"], binding["record_set"] or "devices") in unread_sets)
        records[binding["id"]] = record
    sightings: dict[tuple[str, str], set[tuple[str, str, str]]] = defaultdict(set)
    address_since: dict[tuple[str, str], str] = {}
    identifier_rows = identity.identifiers(store)
    for row in identifier_rows:
        if row["id"] in suspended:
            continue
        strength = evidence.TYPES.get(row["type"])
        if strength == evidence.SIGHTING:
            if row["binding_id"] in holding and row["carried"]:
                sightings[(row["value"], row["carried"])].add((row["binding_id"], row["part"], row["first_seen_at"]))
            continue
        record = records.get(row["binding_id"])
        if record is None:
            continue
        if row["part"] and row["part"] in record.stale:
            record.dated.add((row["type"], row["value"]))
        held = row["value"] if row["type"] == "ip" else row["carried"] if strength == evidence.MAC else ""
        if held:
            key = (row["binding_id"], held)
            address_since[key] = min(address_since.get(key, row["first_seen_at"]), row["first_seen_at"])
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
            record.full.add(row["value"])
    for record in records.values():
        # A short name may repeat across sites: a record a source places at a site is matched by its full names.
        record.names = set(record.full) if record.site else _names(record.full)

    # Values two records of one source share are no one's identity (clones, an iDRAC sharing its host's tag). Every
    # record of the source counts as a holder, including one the last poll did not see or whose value is waiting
    # to be confirmed gone: a clone hidden by a filter or an unread part is still a clone.
    holders: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for row in identifier_rows:
        link = holding.get(row["binding_id"])
        if link is not None and evidence.TYPES.get(row["type"]) in (evidence.STRONG, evidence.MAC):
            holders[(link, "mac" if row["type"] == "mac" else row["type"], row["value"])].add(row["binding_id"])
    # Except one case: a management interface (an iDRAC, an iLO, a BMC) reports the serial of the machine it is
    # part of. A strong value held by exactly one record that is not a management interface, and otherwise only by
    # management interfaces, is that record's identity; the interfaces never take it (they only report it).
    clones: set[tuple[str, str, str]] = set()
    borrowed: set[tuple[str, str, str]] = set()   # (binding, type, value) a management interface only reports
    for key, owners in holders.items():
        if len(owners) < 2:
            continue
        machines = {owner for owner in owners if owner not in records or records[owner].form != "management"}
        if key[1] != "mac" and len(machines) == 1:
            borrowed.update((owner, key[1], key[2]) for owner in owners - machines)
        else:
            clones.add(key)
    for record in records.values():
        record.reported = set(record.strong)
        record.strong = {(kind, value) for kind, value in record.strong
                         if (record.link, kind, value) not in clones and (record.id, kind, value) not in borrowed}
        record.pairs = {(mac, ip) for mac, ip in record.pairs if (record.link, "mac", mac) not in clones}
        record.macs = {mac for mac in record.macs if (record.link, "mac", mac) not in clones}

    def scope(link: str) -> str:
        return str((beats.get(link) or {}).get("scope") or "")

    def reviewed(link: str) -> bool:
        beat = beats.get(link) or {}
        return bool(beat.get("reviewed")) and beat.get("reviewed") == beat.get("revision")

    def label(link: str) -> str:
        return str((beats.get(link) or {}).get("label") or link)

    # Proof between records of two sources.
    edges: dict[tuple[str, str], list[str]] = defaultdict(list)
    downgraded: dict[tuple[str, str], list[str]] = defaultdict(list)
    by_strong: dict[tuple[str, str], list[Record]] = defaultdict(list)
    by_pair: dict[tuple[str, str], list[Record]] = defaultdict(list)
    by_mac: dict[str, list[Record]] = defaultdict(list)
    by_address: dict[tuple[str, str], list[Record]] = defaultdict(list)
    address_links: dict[str, set[str]] = defaultdict(set)
    for record in sorted(records.values(), key=lambda entry: entry.id):
        for value in record.strong:
            by_strong[value].append(record)
        for value in record.pairs:
            by_pair[value].append(record)
        for mac in record.all_macs():
            by_mac[mac].append(record)
        for address in record.all_addresses():
            by_address[(record.link, address)].append(record)
            address_links[address].add(record.link)

    def gate(first: Record, second: Record) -> str:
        """Why proof between these two records cannot join them, or ""."""

        if not (reviewed(first.link) and reviewed(second.link)):
            return "a source's identifiers are not reviewed yet"
        if not (scope(first.link) and scope(first.link) == scope(second.link)):
            return "the two sources are not mapped to one network scope"
        if first.site != second.site:
            return f"sites differ: {first.site or 'none'}, {second.site or 'none'}"
        return ""

    def dated(record: Record, values: set[tuple[str, str]]) -> bool:
        return (not record.current or not fresh(beats.get(record.link), moment)
                or bool(values & record.dated))

    def link_pair(found: list[Record], reason: str, values: set[tuple[str, str]] = frozenset()) -> None:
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
                problem = gate(first, second)
                if problem:
                    downgraded[key].append(f"{reason} ({problem})")
                else:
                    edges[key].append(reason + (" (from the last values read)" if dated(first, values)
                                                or dated(second, values) else ""))

    for (kind, value), found in sorted(by_strong.items()):
        link_pair(found, f"{'serial' if kind == 'serial' else 'SMBIOS UUID'} {value}", {(kind, value)})
    for (mac, ip), found in sorted(by_pair.items()):
        link_pair(found, f"MAC {mac} carrying {ip} in both sources", {("mac", mac)})
    def sighted_now(binding: str, part: str) -> bool:
        """A sighting its source reported in its last complete, recent poll: an address passes to another machine
        when a lease ends, so an old sighting never proves anything."""

        observation = observations[holding_observation[binding]]
        return (fresh(beats.get(holding[binding]), moment) and observation["id"] not in unseen
                and holding[binding] not in overflowing
                and not (part and part in set((observation.get("data") or {}).get("unread") or [])))

    holding_observation = {binding["id"]: binding["observation_id"] for binding in all_bindings
                           if binding["id"] in holding}
    # A sighting: a third system saw this MAC at this address. One record holds the MAC, a record of another source
    # is the only one of its source at that address now, and neither says that address is on another interface.
    # An address can pass from one machine to another, so this join, unlike one on a serial or a MAC, rests only on
    # what is current: the sighting, and the address the other record holds, both from recent complete polls.
    for (mac, ip), seen_by in sorted(sightings.items()):
        holding_mac = by_mac.get(mac) or []
        for first in holding_mac:
            for second_link in sorted(address_links.get(ip, set()) - {first.link}):
                at_address = by_address[(second_link, ip)]
                if len(at_address) != 1:
                    continue
                second = at_address[0]
                if dated(second, {("ip", ip)}):
                    continue
                # The observer is a third source (neither the one that holds the MAC nor the one that holds the
                # address), its recipe was reviewed, it saw this in its latest poll, and the two observations
                # overlap: the observer's latest poll came after the other record began to hold the address, and
                # that record's latest poll came after the sighting began. An address that passed from one machine
                # to another between polls therefore proves nothing.
                held_since = address_since.get((second.id, ip), "")
                second_polled = str((beats.get(second.link) or {}).get("complete_at") or "")
                observers = sorted(binding for binding, part, seen_since in seen_by
                                   if binding not in (first.id, second.id)
                                   and holding[binding] not in (first.link, second.link)
                                   and reviewed(holding[binding]) and sighted_now(binding, part)
                                   and held_since and seen_since
                                   # strictly later: a poll in the same second as the address came back may
                                   # have been taken before it did
                                   and str((beats.get(holding[binding]) or {}).get("complete_at") or "") > held_since
                                   and second_polled >= seen_since
                                   and scope(holding[binding])
                                   and scope(holding[binding]) == scope(first.link) == scope(second.link))
                if not observers:
                    continue
                # Neither may say that address is on an interface with another MAC.
                if any(carried == ip and other != mac for record in (first, second) for other, carried in record.pairs):
                    continue
                link_pair([first, second], f"MAC {mac} seen at {ip} by {label(holding[observers[0]])}",
                          {("mac", mac), ("ip", ip)})

    rows = assertions(store)
    effective = _effective(rows)
    apart = {pair for pair, row in effective.items() if row["kind"] == "not_same_as"}
    confirmed = {pair: row for pair, row in effective.items() if row["kind"] == "same_as"
                 and pair[0] in records and pair[1] in records}

    # Groups by proof, each checked whole.
    sets = _Sets(records)
    for first, second in sorted(edges):
        if (first, second) not in apart:
            sets.join(first, second)
    groups: dict[str, list[Record]] = defaultdict(list)
    for record_id in sorted(records):
        groups[sets.root(record_id)].append(records[record_id])
    joins, conflicts, matched, suggestions, distinct, provisional, attached_report = [], [], [], [], [], [], []
    machines: list[Machine] = []
    accepted: dict[tuple[str, str], list[str]] = {}   # proof within groups the resolver kept whole
    for members in sorted(groups.values(), key=lambda found: found[0].id):
        problem = _group_problem(members, apart)
        if problem and len(members) > 1:
            conflicts.append({"records": sorted(member.describe() for member in members), "reason": problem,
                              "pairs": _pairs_of(members)})
            machines.extend(Machine([member]) for member in members)
            continue
        machine = Machine(members)
        if len(members) > 1:
            ids = {member.id for member in members}
            machine.how = "proven"
            machine.because = sorted({reason for key, found in edges.items() if set(key) <= ids for reason in found})
            accepted.update({key: list(found) for key, found in edges.items() if set(key) <= ids})
            joins.append({"records": machine.records(), "because": machine.because})
        machines.append(machine)

    # What a person or agent said is the same machine is, whatever the evidence; what they said is not, is not.
    # A confirmation never puts together two records someone said are not the same, directly or through others.
    if confirmed:
        index_of = {member.id: index for index, machine in enumerate(machines) for member in machine.members}
        merged = _Sets(range(len(machines)))
        holding_ids = {index: {member.id for member in machine.members} for index, machine in enumerate(machines)}
        for first, second in sorted(confirmed, key=lambda pair: (confirmed[pair]["created_at"], pair)):
            one, other = merged.root(index_of[first]), merged.root(index_of[second])
            if one == other:
                continue
            if _apart_between(holding_ids[one], holding_ids[other], apart):
                conflicts.append({"records": sorted(records[first].describe() for first in (first, second)),
                                  "reason": "confirmed as one machine, but one of them was said not to be the same "
                                            "as a record the other is with"})
                continue
            merged.join(one, other)
            holding_ids[merged.root(one)] = holding_ids[one] | holding_ids[other]
        combined: dict[int, list[int]] = defaultdict(list)
        for index in range(len(machines)):
            combined[merged.root(index)].append(index)
        result = []
        for indexes in sorted(combined.values()):
            if len(indexes) == 1:
                result.append(machines[indexes[0]])
                continue
            members = sorted((member for index in indexes for member in machines[index].members),
                             key=lambda entry: entry.id)
            ids = {member.id for member in members}
            because = sorted({reason for index in indexes for reason in machines[index].because} | {
                f"confirmed by {row['by_whom']}" + (f": {row['reason']}" if row["reason"] else "")
                for pair, row in confirmed.items() if set(pair) <= ids})
            machine = Machine(members, how="confirmed", because=because)
            joins.append({"records": machine.records(), "because": because})
            result.append(machine)
        machines = result

    # Machines whose names fit only each other: one row, marked as matched by name.
    machines, name_suggestions, name_conflicts = _match_names(machines, apart, downgraded,
                                                             {link: scope(link) for link in beats})
    for machine in machines:
        if machine.how == "name":
            matched.append({"records": machine.records(), "because": machine.because})
    suggestions.extend(name_suggestions)
    conflicts.extend(name_conflicts)

    # Machines against what the catalog knows.
    systems = store.systems_list()
    machine_systems = [system for system in systems if system["kind"] in SYSTEM_MACHINE_KINDS]
    system_by_id = {system["id"]: system for system in systems}
    told: dict[str, str] = {}
    refused: set[tuple[str, str]] = set()
    for (first, second), row in effective.items():
        for binding, system_id in ((first, second), (second, first)):
            if binding in records and system_id in system_by_id:
                if system_by_id[system_id]["kind"] in NOT_MACHINES:
                    continue   # a machine is never confirmed as software or a service (the catalog guard)
                if row["kind"] == "same_as":
                    told[binding] = system_id
                else:
                    refused.add((binding, system_id))
    # Machines a person or agent said are the same known system are one machine.
    by_told: dict[str, list[Machine]] = defaultdict(list)
    for machine in machines:
        system_id = next((told[member.id] for member in machine.members if member.id in told), None)
        if system_id is not None:
            by_told[system_id].append(machine)
    for system_id, found in by_told.items():
        # A machine with a record said not to be this system is never joined through it (its own attachment is
        # dropped below); the others confirmed as it are joined among themselves.
        refusing = [machine for machine in found
                    if any((member.id, system_id) in refused for member in machine.members)]
        for machine in refusing:
            conflicts.append({"records": machine.records(), "reason": (
                f"confirmed as {system_by_id[system_id]['name']}, but a record with it was said not to be")})
        found = [machine for machine in found if machine not in refusing]
        if len(found) > 1:
            keep = found[0]
            for other in found[1:]:
                if _apart_between({member.id for member in keep.members}, {member.id for member in other.members},
                                  apart):
                    # Said not to be the same as a record already confirmed as this system: left unattached.
                    for member in other.members:
                        told.pop(member.id, None)
                    conflicts.append({"records": keep.records() + other.records(), "reason": (
                        f"both confirmed as {system_by_id[system_id]['name']}, but said not to be the same")})
                    continue
                keep.members.extend(other.members)
                keep.because.extend(other.because)
                machines.remove(other)
                keep.how = "confirmed"
            keep.members.sort(key=lambda entry: entry.id)
    owners: dict[str, list[int]] = defaultdict(list)
    fits_of: list[list[tuple[dict[str, Any], list[str]]]] = []
    for index, machine in enumerate(machines):
        confirmed_system = next((told[member.id] for member in machine.members if member.id in told), None)
        if confirmed_system is not None and any((member.id, confirmed_system) in refused
                                                for member in machine.members):
            conflicts.append({"records": machine.records(), "reason": (
                f"one record was confirmed as {system_by_id[confirmed_system]['name']}, and another one with it was "
                "said not to be")})
            confirmed_system = None
            fits_of.append([])
            continue
        if confirmed_system is not None:
            machine.system = system_by_id[confirmed_system]
            machine.attached = "confirmed"
            machine.attach_because = [f"confirmed by {row['by_whom']}" + (f": {row['reason']}" if row["reason"] else "")
                                      for pair, row in effective.items() if row["kind"] == "same_as"
                                      and confirmed_system in pair and set(pair) & {m.id for m in machine.members}]
            fits_of.append([])
            continue
        fits = _fits(machine, machine_systems, refused)
        fits_of.append(fits)
        if len(fits) == 1:
            owners[fits[0][0]["id"]].append(index)
        for system in systems:
            if system["kind"] in NOT_MACHINES:
                matched_names = _fit(machine, system)
                if matched_names:
                    distinct.append({"records": machine.records(), "system": system["name"],
                                     "system_kind": system["kind"], "evidence": matched_names})
    taken = {machine.system["id"] for machine in machines if machine.system}
    absorbed: set[int] = set()
    for system_id, indexes in sorted(owners.items()):
        system = system_by_id[system_id]
        if system_id in taken:
            for index in indexes:
                suggestions.append({"records": machines[index].records(), "system": system["name"],
                                    "system_kind": system["kind"], "evidence": fits_of[index][0][1] + [
                                        "that system is already confirmed as another machine"],
                                    "pairs": [(machines[index].members[0].id, system_id)]})
            continue
        if len(indexes) > 1:
            problem = _merge_problem([machines[index].members for index in indexes], apart,
                                     {link: scope(link) for link in beats}, weak=True) or (
                "" if all(any(not _looks_like_address(name) for name in fits_of[index][0][1]) for index in indexes)
                else "one of them fits it only by an address")
            if problem:
                # A known system several separate machines fit is usually a product or a kind of thing ("Synology",
                # "Dell iDRAC"), not one machine: none is attached, and agents are not asked which machine "is" it.
                conflicts.append({"records": sorted(record for index in indexes for record in machines[index].records()),
                                  "reason": f"each fits {system['name']}, but {problem}"})
                continue
            first = machines[indexes[0]]
            for index in indexes[1:]:
                first.members.extend(machines[index].members)
                first.because.extend(machines[index].because)
                absorbed.add(index)
            first.members.sort(key=lambda entry: entry.id)
            first.how = "name"   # whatever proved each part, the whole rests on the names
            first.because.append(f"each names {system['name']}")
        machine = machines[indexes[0]]
        machine.system = system
        evidence_names = sorted({name for index in indexes for name in fits_of[index][0][1]})
        machine.attached = "address" if all(_looks_like_address(name) for name in evidence_names) else "name"
        machine.attach_because = evidence_names
        attached_report.append({"records": machine.records(), "system": system["name"],
                                "system_kind": system["kind"], "evidence": evidence_names})
    for index, fits in enumerate(fits_of):
        if index in absorbed or machines[index].system is not None or len(fits) < 2:
            continue
        conflicts.append({"records": machines[index].records(), "reason": (
            "its names or addresses fit " + ", ".join(sorted(system["name"] for system, _ in fits))),
            "pairs": [(machines[index].members[0].id, system["id"]) for system, _ in fits]})
    machines = [machine for index, machine in enumerate(machines) if index not in absorbed]

    for machine in machines:
        first = min(machine.members, key=lambda member: (member.binding["first_seen_at"], member.id))
        machine.provisional = _system_id(first.binding)
        if machine.system is None:
            provisional.append({"records": machine.records(), "id": machine.provisional})

    resolution = Resolution(machines=sorted(machines, key=lambda machine: machine.id), report={}, checks=[],
                            beats=beats, proof=accepted)
    for machine in resolution.machines:
        resolution.by_id[machine.id] = machine
        for member in machine.members:
            resolution.observation_machine[member.observation["id"]] = machine
            resolution.observation_machine[member.id] = machine
            resolution.by_id.setdefault(_system_id(member.binding), machine)
    resolution.checks = _checks(resolution, suggestions, conflicts, records, system_by_id)
    linked = {member.link for machine in machines for member in machine.members}
    resolution.report = {
        "joins": joins, "matched": matched, "attached": attached_report, "suggestions": suggestions,
        "provisional": provisional, "conflicts": conflicts, "kept_distinct": distinct,
        "counts": {"records": len(records), "machines": len(machines), "joins": len(joins), "matched": len(matched),
                   "attached": sum(machine.system is not None for machine in machines),
                   "suggestions": len(suggestions), "provisional": len(provisional), "conflicts": len(conflicts),
                   "links": len(linked)},
    }
    for section in ("suggestions", "conflicts"):
        for entry in resolution.report[section]:
            entry.pop("pairs", None)
    return resolution


def _looks_like_address(value: str) -> bool:
    return evidence.address(value) is not None


def _fit(machine: Machine, system: dict[str, Any], *, addresses: bool = True) -> list[str]:
    """The names (and, with ``addresses``, addresses) of a machine that are a system's name or aliases. A machine
    a source places at a site is matched by its full names only: a short name may repeat across sites."""

    sited = any(member.site for member in machine.members)
    names = set().union(*(member.full if sited else member.names for member in machine.members))
    own = {evidence.name(value) or "" for value in (system["name"], *system["aliases"])}
    own = {value for value in own if value}
    own = own if sited else _names(own)
    found = names & own
    if addresses:
        mine = set().union(*(member.all_addresses() for member in machine.members))
        found |= mine & ({evidence.address(value) for value in system["aliases"]} - {None})
    return sorted(found)


def _fits(machine: Machine, systems: list[dict[str, Any]], refused: set[tuple[str, str]]
          ) -> list[tuple[dict[str, Any], list[str]]]:
    """The known machine systems a machine is, by name first and by address only when no name fits any."""

    members = {member.id for member in machine.members}

    def allowed(system: dict[str, Any]) -> bool:
        return not any((member, system["id"]) in refused for member in members)

    by_name = [(system, found) for system in systems if allowed(system)
               and (found := _fit(machine, system, addresses=False))]
    if by_name:
        return by_name
    return [(system, found) for system in systems if allowed(system) and (found := _fit(machine, system))]


def _match_names(machines: list[Machine], apart: set[tuple[str, str]],
                 downgraded: dict[tuple[str, str], list[str]], scopes: dict[str, str]
                 ) -> tuple[list[Machine], list[dict[str, Any]], list[dict[str, Any]]]:
    """Machines whose names, addresses or MACs tie them to exactly one machine of other sources, which ties back
    only to them: one row when they share a name and nothing contradicts, else a suggestion; ties to several are a
    conflict. Looked up through an index, so this stays a lookup per value at any size."""

    index: dict[tuple[str, str], set[int]] = defaultdict(set)
    for number, machine in enumerate(machines):
        for member in machine.members:
            for name in member.names:
                index[("name", name)].add(number)
            for address in member.all_addresses():
                index[("address", address)].add(number)
            for mac in member.all_macs():
                index[("mac", mac)].add(number)
    candidates: dict[int, dict[int, set[str]]] = {}
    for number, machine in enumerate(machines):
        found: dict[int, set[str]] = defaultdict(set)
        mine = machine.links
        for member in machine.members:
            keys = ([("name", name) for name in member.names] + [("address", a) for a in member.all_addresses()]
                    + [("mac", mac) for mac in member.all_macs()])
            for key in keys:
                for other_number in index.get(key, ()):
                    if other_number == number:
                        continue
                    other = machines[other_number]
                    if other.links & mine:
                        continue
                    if not all(_compatible(member.form, theirs.form) for theirs in other.members):
                        continue
                    # What a person or agent said is not the same machine is never offered again.
                    if any(tuple(sorted((mine_member.id, theirs.id))) in apart for mine_member in machine.members
                           for theirs in other.members):
                        continue
                    kind, value = key
                    found[other_number].add(f"MAC {value}" if kind == "mac" else value)
        candidates[number] = found
    merged = _Sets(range(len(machines)))
    suggestions, conflicts = [], []
    reasons: dict[int, list[str]] = defaultdict(list)
    for number, found in sorted(candidates.items()):
        if len(found) > 1:
            conflicts.append({"records": machines[number].records(),
                              "reason": "its names or addresses fit " + "; ".join(sorted(
                                  " + ".join(machines[other].records()) + f" ({', '.join(sorted(shared))})"
                                  for other, shared in found.items())),
                              "pairs": [(machines[number].members[0].id, machines[other].members[0].id)
                                        for other in sorted(found)]})
            continue
        if len(found) != 1:
            continue
        (other, shared), = found.items()
        if other < number or set(candidates.get(other, {})) != {number}:
            continue
        first, second = machines[number], machines[other]
        names = sorted(value for value in shared if not value.startswith("MAC ") and evidence.address(value) is None)
        members = first.members + second.members
        problem = _merge_problem([first.members, second.members], apart, scopes, weak=True)
        if not problem and not names:
            problem = "only an address or MAC is shared, not a name"
        ids = {member.id for member in members}
        proof = sorted(reason for key, found_reasons in downgraded.items() if set(key) <= ids
                       for reason in found_reasons)
        if problem:
            suggestions.append({"records": first.records(), "with": second.records(),
                                "evidence": sorted(shared) + proof + [f"not matched automatically: {problem}"],
                                "pairs": [(first.members[0].id, second.members[0].id)]})
            continue
        merged.join(number, other)
        reasons[number] = [f"same name {', '.join(names)}"] + [f"also {value}" for value in sorted(shared)
                                                                if value not in names] + proof
    combined: dict[int, list[int]] = defaultdict(list)
    for number in range(len(machines)):
        combined[merged.root(number)].append(number)
    result = []
    for numbers in sorted(combined.values()):
        if len(numbers) == 1:
            result.append(machines[numbers[0]])
            continue
        members = sorted((member for number in numbers for member in machines[number].members),
                         key=lambda entry: entry.id)
        because = [reason for number in numbers for reason in machines[number].because]
        because += [reason for number in numbers for reason in reasons.get(number, [])]
        result.append(Machine(members, how="name", because=because))
    return result, suggestions, conflicts


def _merge_problem(parts: list[list[Record]], apart: set[tuple[str, str]], scopes: dict[str, str], *,
                   weak: bool) -> str:
    """Why these parts cannot be one machine, or "": the one rule every way of putting records together goes through.

    Always: one record per source, compatible forms, no contradicting strong identifier, nothing said not to be the
    same, one site. For a merge on weak evidence (names, a known system's name) also: one mapped network scope (the
    same name in two networks is not one machine), and addresses that do not disagree between the parts."""

    members = [member for part in parts for member in part]
    problem = _group_problem(members, apart)
    if problem:
        return problem
    if len({member.site for member in members}) != 1:
        return "their sites differ"
    if weak:
        found = {scopes.get(member.link, "") for member in members}
        if len(found) != 1 or "" in found:
            return "their sources are not mapped to one network scope"
        held = [set().union(*(member.all_addresses() for member in part)) for part in parts]
        for index, mine in enumerate(held):
            for theirs in held[index + 1:]:
                if mine and theirs and not mine & theirs:
                    return f"their addresses differ: {', '.join(sorted(mine))} and {', '.join(sorted(theirs))}"
    return ""


def _apart_between(first: set[str], second: set[str], apart: set[tuple[str, str]]) -> bool:
    return any(tuple(sorted((one, other))) in apart for one in first for other in second)


def _pairs_of(members: list[Record]) -> list[tuple[str, str]]:
    return [(first.id, second.id) for index, first in enumerate(members) for second in members[index + 1:]]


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


def _checks(resolution: Resolution, suggestions: list[dict[str, Any]], conflicts: list[dict[str, Any]],
            records: dict[str, Record], systems: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """What agents are asked to check: one question per pair of a suggestion or conflict, "are these one machine?",
    with what is known about each side, so an agent can look at the machine and answer."""

    found: dict[tuple[str, str], dict[str, Any]] = {}
    # Rows matched by name are checked too, so a wrong one is found by an agent rather than by the owner; they come
    # after the records kept apart, which are the ones still shown twice.
    verify = [{"pairs": [(machine.members[0].id, member.id) for member in machine.members[1:]
                         if member.link != machine.members[0].link],
               "reason": "shown as one machine because " + "; ".join(machine.because[:3]), "verify": True}
              for machine in resolution.machines if machine.how == "name"]
    def place(side: str) -> str:
        machine = resolution.machine(side)
        return machine.id if machine is not None else side

    for entry in suggestions + conflicts + verify:
        for first, second in entry.get("pairs") or []:
            key = tuple(sorted((first, second)))
            if key in found:
                continue
            if not entry.get("verify") and place(first) == place(second):
                continue   # kept apart once, put together since (a later pass): no longer a question
            sides = []
            for side in key:
                if side in records:
                    record = records[side]
                    known = sorted(record.all_addresses())[:3] + sorted(record.all_macs())[:2]
                    sides.append({"id": side, "name": record.describe(),
                                  "about": ", ".join(known) or "no address or MAC known"})
                elif side in systems:
                    sides.append({"id": side, "name": f"{systems[side]['name']} (known from agents' work)",
                                  "about": ", ".join(systems[side]["aliases"][:4]) or "no aliases"})
            if len(sides) != 2:
                continue
            why = entry.get("reason") or ", ".join(entry.get("evidence") or [])
            # Everything the agent is shown: a check whose evidence or sides changed is a new question.
            members = [sorted(member.id for member in machine.members) if (machine := resolution.machine(side))
                       else [side] for side in key]
            fingerprint = hashlib.sha256(json.dumps(
                [key, why, sides, members, bool(entry.get("verify"))], sort_keys=True).encode("utf-8")
            ).hexdigest()[:16]
            found[key] = {"pair": list(key), "sides": sides, "why": why, "fingerprint": fingerprint,
                          "verify": bool(entry.get("verify"))}
    return sorted(found.values(), key=lambda check: (check["verify"], check["pair"]))


def describe(found: dict[str, Any]) -> str:
    """The report in plain words."""

    counts = found["counts"]
    lines = [f"{counts['records']} machine records from {counts['links']} sources make {counts['machines']} "
             f"machines: {counts['joins']} joined on proof, {counts.get('matched', 0)} matched by name, "
             f"{counts.get('attached', 0)} attached to known systems, {counts['suggestions']} suggested matches "
             f"and {counts['conflicts']} conflicts left for agents to check. Nothing was changed."]
    sections = (
        ("Joined (proof in both sources, or confirmed)", found["joins"],
         lambda item: f"{' + '.join(item['records'])}: {'; '.join(item['because'])}"),
        ("Matched by name (one row; not proven)", found.get("matched", []),
         lambda item: f"{' + '.join(item['records'])}: {'; '.join(item['because'])}"),
        ("Attached to a known system", found.get("attached", []),
         lambda item: f"{' + '.join(item['records'])} -> {item['system']} ({item['system_kind']}): "
                      f"{', '.join(item['evidence'])}"),
        ("Suggested (left apart; agents are asked to check)", found["suggestions"],
         lambda item: f"{' + '.join(item['records'])} -> "
                      + (f"{item['system']} ({item['system_kind']})" if "system" in item
                         else " + ".join(item["with"])) + f": {', '.join(item['evidence'])}"),
        ("Conflicts (kept apart; agents are asked to check)", found["conflicts"],
         lambda item: f"{' + '.join(item['records'])}: {item['reason']}"),
        ("Kept distinct (not machines)", found["kept_distinct"],
         lambda item: f"{item['system']} ({item['system_kind']}) names {' + '.join(item['records'])}: "
                      f"{', '.join(item['evidence'])}"),
        ("Machines only sources know, by their own id", found["provisional"],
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
