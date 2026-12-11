"""Read-only infrastructure facts and dated work, backed by active memories."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime
from ipaddress import ip_address
from typing import Any

SERVER_AREA = "Servers and virtual machines"
TRUSTED = {"observed", "user_stated"}
_DATE = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|(?:January|February|March|April|May|June|July|August|September|"
                   r"October|November|December) \d{1,2}, \d{4})\b", re.I)
_DATES = re.compile(r"^(?:(?:as of|on|observed|verified)\s+)?(" + _DATE.pattern + r")[,: ]+", re.I)
_PLATFORM = re.compile(r"\b(?:Ubuntu(?: Server)?(?: \d{2}\.\d{2}(?:\.\d+)?)?|Debian(?: \d+)?|"
                       r"Windows(?: Server)?(?: \d{2,4})?|(?:VMware )?ESXi(?: \d+(?:\.\d+)*)?|"
                       r"Proxmox(?: VE)?(?: \d+(?:\.\d+)*)?|Rocky Linux(?: \d+(?:\.\d+)*)?)\b", re.I)
_CPU = re.compile(r"(?<![\d.])(\d{1,4})\s*(vCPUs?|logical CPUs?|CPU cores?)\b", re.I)
_SIZE = r"(\d+(?:\.\d+)?)\s*(TiB|GiB|MiB|TB|GB|MB)"
_MEMORY = re.compile(_SIZE + r"\s+(?:of\s+)?(?:RAM|memory)\b|\b(?:RAM|memory)\s*[:=]\s*" + _SIZE, re.I)
_SWAP = re.compile(_SIZE + r"\s+(?:of\s+)?swap\b", re.I)
_DISK = re.compile(_SIZE + r"\s+(?:virtual\s+)?(?:disk|storage)\b", re.I)
_CPU_AND_RAM = re.compile(_CPU.pattern + r"\s*(?:,|and|/)\s*" + _SIZE + r"\s+with CPU/memory hot-add\b", re.I)
_HOSTNAME = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9-]*)*\.[A-Za-z][A-Za-z0-9-]*\b")
_ADDRESS = re.compile(r"(?<![\w.:])(?:\d{1,3}\.){3}\d{1,3}(?!\d|\.\d)")
_ASSERTION = re.compile(r"\b(?:plan(?:s|ned|ning)?|propos(?:e|es|ed|ing|al)|would|will|should|could|can|might|if|not|no longer|"
                        r"formerly|previously|historically|grow from|resize from)\b", re.I)
_EVENTS = (
    ("Deployment", re.compile(r"\b(?:deployed|upgraded|rolled back) (?:on|to|from|as|behind)\b", re.I)),
    ("Recovery", re.compile(r"\b(?:was |were )?(?:restored|repaired|recovered|restarted)(?:[.! ]|$)", re.I)),
    ("Storage", re.compile(r"\b(?:moved|migrated|extended) (?:to|from)\b", re.I)),
    ("Configuration", re.compile(r"\b(?:was |were )(?:re-)?(?:resized|increased|added|installed|enabled|disabled|replaced)\b", re.I)),
    ("Backup", re.compile(r"\b(?:took|completed|created|verified)\b.{0,65}\bbackup\b", re.I)),
)
_ROLES = (
    ("CI builds", re.compile(r"\b(?:CI runners?|CI Docker engine|build runners?)\b", re.I)),
    ("Development workloads", re.compile(r"\b(?:development containers?|development workloads?|dev engine)\b", re.I)),
)


def applies(entry: dict[str, Any], area: str) -> bool:
    return entry["kind"] == "server" or area == SERVER_AREA and entry["kind"] == "device"


def _day(text: str) -> str | None:
    if found := _DATE.search(text):
        value = found[0]
        try:
            return (date.fromisoformat(value) if value[0].isdigit()
                    else datetime.strptime(value, "%B %d, %Y").date()).isoformat()
        except ValueError:
            pass
    return None


def _pattern(names: list[str]) -> str:
    return r"(?<![\w.-])(?:" + "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True)) + r")(?![\w-]|\.[\w])"


def _first_statement(text: str) -> str:
    return re.split(r"\n|(?<=[.!?])\s+(?=[A-Z])", text.strip(), maxsplit=1)[0][:600]


def _ip(value: str) -> dict[str, str] | None:
    try:
        ip = ip_address(value)
    except ValueError:
        return None
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast:
        return None
    return {"value": str(ip), "sort": f"{ip.version}:{int(ip):039d}"}


def _quantity(found: re.Match) -> str:
    quantity, unit = (group for group in found.groups() if group is not None)
    return f"{quantity} {unit}"


def _claims(statement: str, names: str, *, own: bool) -> dict[str, str]:
    # Match a statement about the host itself. Specs on a VM it runs or a
    # container limit elsewhere in the memory do not describe this host.
    statement = _DATES.sub("", statement)
    prefix = re.match(rf"^(?:the\s+)?{names}(?:'s)?(?:\s*\([^)]*\))?\s*(?P<verb>(?:is|has|runs|uses|reports)\b|:)",
                      statement, re.I)
    if not prefix:
        if not own or not re.match(r"^(?:CPU|RAM|memory|operating system|management IP|swap|storage)\s*:", statement, re.I):
            return {}
        body = statement
    else:
        body = re.split(r";|\b(?:while|whereas|and (?:its|the) containers?)\b", statement[prefix.end():], maxsplit=1)[0]
    if _ASSERTION.search(body):
        return {}
    # Parenthetical values, host names, and OS assertions have priority over
    # other addresses/OS names buried in instructions.
    result = {}
    if prefix:
        identity = prefix[0]
        if not _ASSERTION.search(identity) and (found := re.search(r"\(\s*(?:IP(?: address)?[: ]+)?(" + _ADDRESS.pattern + r")", identity, re.I)):
            result["address"] = found[1]
        if found := re.match(r"\s*(?:reachable\s+at|at|on)\s+(" + _ADDRESS.pattern + r")", body, re.I):
            result["address"] = found[1]
    elif statement.lower().startswith("management ip") and (found := _ADDRESS.search(body)):
        result["address"] = found[0]
    if found := re.match(r"\s*(?:(?:an?|the)\s+)?(" + _PLATFORM.pattern + r")", body, re.I):
        result["platform"] = found[1]
    elif not prefix and statement.lower().startswith("operating system") and (found := _PLATFORM.search(body)):
        result["platform"] = found[0]
    # Only a host-level resource declaration supplies numeric specs.
    if prefix and prefix.group("verb").lower() not in ("has", "reports", ":"):
        return result
    resource_body = re.split(r"\b(?:runs?|hosting|hosts?|containers?|guests?|which|whose)\b", body, maxsplit=1, flags=re.I)[0]
    for key, pattern in (("cpu", _CPU), ("memory", _MEMORY), ("swap", _SWAP), ("storage", _DISK)):
        if found := pattern.search(resource_body):
            result[key] = _quantity(found)
    if "memory" not in result and (paired := _CPU_AND_RAM.search(resource_body)):
        result["memory"] = f"{paired[3]} {paired[4]}"
    return result


def _field(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    # The newest dated observation wins only against older dated evidence.
    # Keep undated and same-day disagreement visible alongside that value.
    ordered = sorted(candidates, key=lambda item: (item["date"] or "", item["source"]), reverse=True)
    distinct: dict[str, dict[str, Any]] = {}
    for item in ordered:
        distinct.setdefault(item["value"].casefold(), item)
    primary, *alternatives = distinct.values()
    uncertain = any(not item["date"] or item["date"] == primary["date"] for item in alternatives)
    return {**primary, "alternatives": alternatives, "uncertain": uncertain}


def service_mentions(systems: dict[str, dict[str, Any]], elsewhere: dict[str, list[dict[str, Any]]]
                     ) -> dict[str, list[dict[str, Any]]]:
    """Index candidate service identities for claims filed under the host."""

    found = defaultdict(list)
    for system_id, records in elsewhere.items():
        service = systems.get(system_id)
        if service and service["kind"] in ("service", "software", "project"):
            for record in records:
                owner = systems.get(record.get("system_id"))
                if owner and applies(owner, owner["area"]):
                    found[record["id"]].append(service)
    return found


def read(system: dict[str, Any], own: list[dict[str, Any]], named: list[dict[str, Any]],
         systems: dict[str, dict[str, Any]], questioned: set[str],
         mentions: dict[str, list[dict[str, Any]]], *, work: bool = False) -> dict[str, Any]:
    """Project bounded claims and direct hosting relationships, never a live inventory."""

    aliases = [system["name"], *system["aliases"]]
    names = _pattern(aliases)
    identity = re.compile(names, re.I)
    facts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    services = {}
    relations = {}
    events = {}
    roles = {}
    owned = {record["id"] for record in own}
    for record in (*own, *named):
        if record["verification"] not in TRUSTED or record["id"] in questioned:
            continue
        source = record["id"]
        text = _first_statement(record["text"])
        dated = _DATES.match(text)
        day = _day(dated[1]) if dated else None
        other = systems.get(record.get("system_id"))
        filed_here = source in owned
        if record["facet"] in ("about", "access", "where", "status") and record["kind"] in ("fact", "status"):
            for key, value in _claims(text, names, own=filed_here).items():
                if key != "address" or _ip(value):
                    facts[key].append({"value": value, "date": day, "source": source})
            candidates = mentions.get(source, []) if filed_here else [other] if other else []
            for candidate in candidates:
                if candidate["id"] == system["id"] or candidate["kind"] not in ("service", "software", "project"):
                    continue
                related_id = candidate["id"]
                if related_id not in relations:
                    service = _pattern([candidate["name"], *candidate["aliases"]])
                    relations[related_id] = re.compile(
                        rf"{service}(?:\s+(?:production|test|shared|server)|\s*\([^)]*\))*\s+"
                        rf"(?:runs (?:in [^.;]{{1,40}} )?on|is hosted on) (?:host )?{names}|"
                        rf"{names} (?:hosts|runs) (?:the )?{service}|"
                        rf"identity on {names}: container hostname {service}", re.I)
                if relations[related_id].search(text) and not _ASSERTION.search(text):
                    services[related_id] = {"id": related_id, "name": candidate["name"], "source": source, "date": day}
            if identity.search(text) and not _ASSERTION.search(text):
                for label, pattern in _ROLES:
                    if pattern.search(text):
                        roles[label] = {"label": label, "source": source}
                if filed_here and re.search(r"(?im)^\s*-\s*dev(?:elopment)? engine\s*\(", record["text"]):
                    roles["Development workloads"] = {"label": "Development workloads", "source": source}
        if (work and day and not text.lower().startswith("as of ") and identity.search(text)
                and record["kind"] not in ("procedure", "decision", "rule")):
            event_text = _DATES.sub("", text)
            if not _ASSERTION.search(event_text):
                for label, pattern in _EVENTS:
                    if pattern.search(event_text):
                        headline = event_text.rstrip(".")
                        if len(headline) > 150:
                            headline = headline[:147].rsplit(" ", 1)[0] + "…"
                        events.setdefault((day, headline.casefold()), {"date": day, "type": label,
                                                                      "title": headline, "source": source})
                        break

    fields = {key: _field(values) for key, values in facts.items() if key != "address"}
    address = _field(facts["address"]) if facts["address"] else None
    addresses = {ip["value"]: ip for value in aliases if (ip := _ip(value))}
    for item in facts["address"]:
        addresses.update({item["value"]: _ip(item["value"])})
    if address is None and len(addresses) == 1:
        address = {"value": next(iter(addresses)), "date": None, "source": None, "alternatives": []}
    addresses = sorted(addresses.values(), key=lambda item: item["sort"])
    if address:
        address["sort"] = _ip(address["value"])["sort"]
    hostname = next((alias for alias in aliases if _HOSTNAME.fullmatch(alias)), None)
    return {
        "address": address, "addresses": addresses, "hostname": hostname, "facts": fields,
        "roles": list(roles.values()),
        "services": sorted(services.values(), key=lambda service: service["name"].casefold()),
        "observed_on": max((item["date"] for item in (*fields.values(), address or {})
                            if item.get("date") and not item.get("uncertain")), default=None),
        "work": sorted(events.values(), key=lambda event: (event["date"], event["title"]), reverse=True),
    }
