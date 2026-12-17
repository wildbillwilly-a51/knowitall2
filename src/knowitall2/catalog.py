"""What KnowItAll2 knows, organized by system: the vocabulary, profiles, status, and the user's additions.

A system is anything agents work with or on: a service, a server, a device, a
piece of software, a project, or a practice. Each memory is filed under at
most one system, in one part of its profile (a facet). The background catalog
pass (``learning.cataloguer``) files memories and writes each system's plain
summary and what is missing. This module turns that into profiles, without
any model calls.

A memory often names more than the one system it is filed under (the iDRAC
addresses of several hosts, filed under the homelab). A profile also counts the
memories filed elsewhere that name the system by its name or one of its own
aliases, so a part known only from such a memory is not reported missing.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from .store import Store

AREAS = (
    "Accounts and sign-in", "Servers and virtual machines", "Networking", "Storage and backups",
    "Home, cameras, and media", "Code and deployment", "AI and developer tools", "Apps and websites",
    "Projects and practices", "Other",
)
KINDS = ("service", "server", "device", "software", "project", "practice", "other")
INFRASTRUCTURE_KINDS = ("service", "server", "device", "software")
FACETS: dict[str, str] = {
    "about": "What it is",
    "where": "Where it is",
    "access": "How agents reach it",
    "signin": "Where the sign-in is kept",
    "can_do": "What agents can do with it",
    "howto": "How-tos",
    "rule": "Your rules",
    "decision": "Decisions",
    "lesson": "Lessons learned",
    "status": "Current state",
    "other": "Other notes",
}
# What a service, server, device, or software profile needs before it is complete.
ESSENTIAL_FACETS = ("where", "access", "signin")
# Evidence that agents really work with a system: an observed memory in one of these parts.
WORKING_FACETS = ("access", "can_do", "howto", "where")
READY_DAYS = 90
FACET_KINDS = {"howto": "procedure", "rule": "rule", "decision": "decision", "lesson": "lesson"}
_NON_WORD = re.compile(r"[\W_]+")


# The agent's own tools on the workstation: the shells, the agents themselves, and the programs they run
# commands with. What is known about them is quirks, which belong at the command (``commands``), so the agent
# naming one in its own words ("run one-off PowerShell", "both Claude and Codex can use it") is no sign the
# work needs its file: of 13 pointers to codex.md in two days, 2 were relevant, and powershell.md 1 of 6
# (docs/research/2026-10-13-root-causes/pointers.md). Area and kind alone do not tell them from Hermes or
# OpenClaw, which agents work on, so a system is one when its name or an alias is on this list and it is
# filed as software (or other), or when it is a script of the workstation's own (``WORKSTATION_SCRIPTS``).
WORKSTATION_TOOLS = (
    "Claude Code", "Claude Code CLI", "Claude desktop app", "Claude Desktop", "Claude app", "Codex", "Codex CLI",
    "OpenAI Codex", "Codex app", "Codex desktop app", "cua_repl", "Computer Use REPL", "PowerShell",
    "Windows PowerShell", "pwsh", "Git Bash", "Git for Windows", "Git Bash on Windows", "Command Prompt", "cmd.exe",
    "Windows Terminal", "WSL", "WSL2", "WSL Ubuntu", "Windows Subsystem for Linux", "Windows OpenSSH",
    "OpenSSH on Windows", "GitHub CLI", "gh CLI", "Docker Desktop", "Visual Studio Code", "VS Code", "winget",
)
WORKSTATION_KINDS = ("software", "other")
# A script the workstation runs, catalogued as software of its own (save-local-work.ps1).
WORKSTATION_SCRIPTS = (".ps1", ".psm1", ".sh", ".bat", ".cmd")


def area_for(kind: str, area: object) -> str:
    """The area a system is shown in: every project and practice together, others as filed."""

    if kind in ("project", "practice"):
        return "Projects and practices"
    return area if area in AREAS else "Other"


def normalize_name(name: str) -> str:
    return " ".join(_NON_WORD.split(name.casefold())).strip()


_WORKSTATION_NAMES = frozenset(normalize_name(name) for name in WORKSTATION_TOOLS)


def workstation_tool(name: str, kind: str, aliases: Sequence[str] = ()) -> bool:
    """Whether a system is one of the agent's own tools on the workstation (``WORKSTATION_TOOLS``): decided from
    its name, aliases, and kind alone, the same way every time, without a model."""

    if kind not in WORKSTATION_KINDS:
        return False
    if str(name).strip().casefold().endswith(WORKSTATION_SCRIPTS):
        return True
    return any(normalize_name(str(item)) in _WORKSTATION_NAMES for item in (name, *aliases))


def system_id_for(name: str) -> str:
    return "sys-" + hashlib.sha256(normalize_name(name).encode("utf-8")).hexdigest()[:12]


def find_system(systems: list[dict[str, Any]], name: str, *, kind: str | None = None) -> dict[str, Any] | None:
    """The system called ``name`` or known by it as an alias; with ``kind``, only one of a fitting kind
    (``kinds_fit``), so a machine never joins the software running on it."""

    wanted = normalize_name(name)
    if not wanted:
        return None
    for system in systems:
        if kind is not None and not kinds_fit(kind, system["kind"]):
            continue
        if wanted == normalize_name(system["name"]) or wanted in (normalize_name(alias) for alias in system["aliases"]):
            return system
    return None


def find_systems(systems: list[dict[str, Any]], name: str, *, kind: str,
                 machine_names: set[str] = frozenset()) -> list[dict[str, Any]]:
    """Every system of a fitting kind called ``name``, then every one known by it as an alias (the catalog guard).
    For software, a service, a project or a practice, an alias that identifies a machine (``machine_alias``) is
    only a word to search by: it never decides where a memory is filed."""

    wanted = normalize_name(name)
    if not wanted:
        return []
    named, aliased = [], []
    for system in systems:
        if not kinds_fit(kind, system["kind"]):
            continue
        if wanted == normalize_name(system["name"]):
            named.append(system)
            continue
        guarded = not is_machine(system["kind"]) and system["kind"] != "other"
        if any(wanted == normalize_name(alias) for alias in system["aliases"]
               if not (guarded and machine_alias(alias, machine_names))):
            aliased.append(system)
    return named + aliased


# The catalog guard (docs/source-identity-design.md, "Catalog guard"). Machines (servers and devices) and what runs
# on them or is worked on (software, services, projects, practices) are different things: the model may propose a
# filing, but code keeps them apart, and never gives software a name or address that identifies a machine.
MACHINE_KINDS = ("server", "device")


def is_machine(kind: str) -> bool:
    return kind in MACHINE_KINDS


def kinds_fit(first: str, second: str) -> bool:
    """Whether a system of one kind may be filed as, or join, one of the other: never a machine with software, a
    service, a project or a practice. ``other`` (not yet known) fits either."""

    return "other" in (first, second) or is_machine(first) == is_machine(second)


def machine_names(store: Store) -> set[str]:
    """The names and addresses that identify machines linked sources report now (normalized, with the short form of
    each host name), for ``machine_alias``."""

    found: set[str] = set()
    for (value,) in store.connection.execute(
            "SELECT DISTINCT i.value FROM identifiers i JOIN source_bindings b ON b.id = i.binding_id "
            "WHERE i.type IN ('name', 'sysname', 'fqdn', 'ip') AND i.gone_at IS NULL AND b.inactive_at IS NULL"):
        text = str(value or "")
        found.add(normalize_name(text))
        short = text.split(".")[0]
        if "." in text and len(short) >= 3 and not _ADDRESS.match(text):
            found.add(normalize_name(short))
    found.discard("")
    return found


_ADDRESS = re.compile(r"^\s*(\d{1,3}(\.\d{1,3}){3}|[0-9a-f]*:[0-9a-f:]+)(/\d+)?\s*$", re.IGNORECASE)


def machine_alias(alias: str, names: set[str]) -> bool:
    """Whether an alias identifies a machine: an IP address, or a name (or host name) a linked source reports for
    one. Such an alias is not given to software, a service, a project or a practice."""

    text = str(alias or "").strip()
    if _ADDRESS.match(text):
        return True
    if normalize_name(text) in names:
        return True
    short = text.split(".")[0]
    return "." in text and len(short) >= 3 and normalize_name(short) in names


def fresh_system_id(store: Store, name: str, kind: str) -> str:
    """The id for a new system: from its name, as always, unless a system of a kind that does not fit already holds
    that id (a VM named like the software it runs); then from its name and kind, so neither replaces the other."""

    system_id = system_id_for(name)
    existing = store.system(system_id)
    if existing is None or kinds_fit(kind, existing["kind"]):
        return system_id
    return "sys-" + hashlib.sha256(f"{normalize_name(name)}\x1f{kind}".encode("utf-8")).hexdigest()[:12]


def profile_fingerprint(records: list[dict[str, Any]], elsewhere: list[dict[str, Any]] = ()) -> str:
    """Identifies which memories a system's summary was written from, so it is rewritten only after changes."""

    body = "\n".join(sorted(f"{item['id']}:{item['facet']}" for item in records))
    if elsewhere:   # an empty list keeps the fingerprint of a profile written before memories named elsewhere counted
        body += "\nnamed:" + ",".join(sorted(f"{item['id']}:{item['facet']}" for item in elsewhere))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def named_elsewhere(store: Store, *, records: list[dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """For each system, the active memories filed under something else (another system, a project, or nothing)
    that name it by its name or one of its own aliases, oldest first, with their notes.

    ``records`` is ``store.noted_records()``, when the caller already read it."""

    from . import known

    table = known.system_table(store.connection)
    found: dict[str, list[dict[str, Any]]] = {}
    if not table:
        return found
    for item in store.noted_records() if records is None else records:
        for system_id in known.named(item["text"], table):
            if system_id != item["system_id"]:
                found.setdefault(system_id, []).append(item)
    return found


def profile(store: Store, system: dict[str, Any], *, now: datetime | None = None,
            elsewhere: dict[str, list[dict[str, Any]]] | None = None,
            records: list[dict[str, Any]] | None = None, include_records: bool = True) -> dict[str, Any]:
    """One system's profile: its memories by part, what is missing, its status, and when it was last seen working.

    ``elsewhere`` is ``named_elsewhere(store)`` and ``records`` the system's own ``store.system_records``, worked
    out once when profiling many systems."""

    moment = now or datetime.now(timezone.utc)
    records = store.system_records(system["id"]) if records is None else records
    named = (named_elsewhere(store) if elsewhere is None else elsewhere).get(system["id"], [])
    by_facet: dict[str, list[dict[str, Any]]] = {}
    for item in records:
        by_facet.setdefault(item["facet"] if item["facet"] in FACETS else "other", []).append(item)
    infrastructure = system["kind"] in INFRASTRUCTURE_KINDS
    known_parts = set(by_facet) | {item["facet"] for item in named}
    missing = [facet for facet in ESSENTIAL_FACETS if infrastructure and facet not in known_parts]
    seen = max(
        (item["confirmed_at"] or item["created_at"] for item in records
         if item["verification"] == "observed" and item["facet"] in WORKING_FACETS),
        default=None,
    )
    projects: dict[str, int] = {}
    for item in records:
        if item["project_id"]:
            projects[item["project_id"]] = projects.get(item["project_id"], 0) + 1
    return {
        **system,
        "memories": len(records),
        **({"facets": [
            {"facet": facet, "label": label, "memories": [memory_source(item) for item in by_facet[facet]]}
            for facet, label in FACETS.items() if facet in by_facet
        ], "elsewhere": [memory_source(item) for item in reversed(named)]} if include_records else {}),
        "missing": [{"facet": facet, "label": FACETS[facet]} for facet in missing],
        "last_seen_working": seen,
        "status": status_of(system["kind"], missing, seen, len(records), moment),
        "main_project": max(projects, key=projects.get) if projects else None,
    }


def status_of(kind: str, missing: list[str], seen: str | None, count: int, now: datetime) -> dict[str, str]:
    """A plain status: ready to use, partly known, or only mentioned; projects and practices have none."""

    if kind not in INFRASTRUCTURE_KINDS:
        return {"key": kind, "label": "Project" if kind == "project" else "Practice" if kind == "practice" else "Notes"}
    recent = seen is not None and _parse(seen) >= now - timedelta(days=READY_DAYS)
    if not missing and recent:
        return {"key": "ready", "label": "Ready to use"}
    if count <= 2 and len(missing) == len(ESSENTIAL_FACETS):
        return {"key": "mentioned", "label": "Only mentioned"}
    return {"key": "partial", "label": "Partly known"}


def overview(store: Store, *, now: datetime | None = None, noted: list[dict[str, Any]] | None = None,
             elsewhere: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """Every system, grouped by area, with its status and how much is known and missing."""

    # One read of every filed memory, grouped by system, instead of one query per system (251 queries took
    # half a minute on a real database, 2026-12-05).
    noted = store.noted_records() if noted is None else noted
    by_system: dict[str | None, list[dict[str, Any]]] = {}
    for record in noted:
        by_system.setdefault(record["system_id"], []).append(record)
    elsewhere = named_elsewhere(store, records=noted) if elsewhere is None else elsewhere
    areas: dict[str, list[dict[str, Any]]] = {}
    for system in store.systems_list():
        if not by_system.get(system["id"]):
            continue
        item = profile(store, system, now=now, elsewhere=elsewhere, records=by_system[system["id"]],
                       include_records=False)
        areas.setdefault(area_for(system["kind"], system["area"]), []).append({
            "id": item["id"], "name": item["name"], "kind": item["kind"], "summary": item["summary"],
            "aliases": item["aliases"], "latest": max(record["created_at"] for record in by_system[item["id"]]),
            "status": item["status"], "memories": item["memories"],
            "missing": len(item["missing"]) + len(item["gaps"]),
        })
    return {
        "areas": [{"area": area, "systems": sorted(areas[area], key=lambda entry: entry["name"].casefold())}
                  for area in AREAS if area in areas],
        "general": len(by_system.get(None, ())),
        "unfiled": store.count_unnoted(),
    }


def tell(memory: Any, system: dict[str, Any], facet: str, text: str) -> Any:
    """The user fills in part of a system's profile, in their own words."""

    if facet not in FACETS:
        raise ValueError(f"unknown part {facet!r}")
    result = memory.remember(
        text, kind=FACET_KINDS.get(facet, "fact"), subjects=[system["name"]], scope="global", source="user",
        detect_project=False,
    )
    headline = " ".join(text.split())
    memory.store.set_note(
        result.record.id, headline=headline if len(headline) <= 120 else headline[:117].rstrip() + "...",
        system_id=system["id"], facet=facet, written_by="user", now=memory.now(),
    )
    return result


def memory_source(item: dict[str, Any]) -> dict[str, Any]:
    return {key: item[key] for key in (
        "id", "headline", "text", "kind", "verification", "created_at", "confirmed_at", "source_agent",
        "source_kind", "scope", "project_name", "recall_count",
    )}


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
