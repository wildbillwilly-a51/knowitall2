"""The dashboard's readable view of the catalog and its supporting memories."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any

from .. import catalog
from ..memory import fts_query
from ..store import Store
from . import inventory

SECTION_TITLES = {
    "about": "What it does",
    "where": "Where it runs",
    "access": "How to reach it",
    "signin": "Sign-in",
    "can_do": "What you can do",
    "howto": "How-tos",
    "backup": "Backups and recovery",
    "build": "Builds and deployments",
    "troubleshooting": "Troubleshooting",
    "rule": "Your rules",
    "decision": "Decisions",
    "lesson": "Lessons learned",
    "status": "Current state",
}
TOPICS = (
    ("backup", re.compile(r"\b(?:backups?|restor(?:e|es|ing)|offsite|disaster recovery)\b", re.I)),
    ("build", re.compile(r"\b(?:pipelines?|deploy(?:s|ed|ment|ments|ing)?|container registry|CI jobs?)\b", re.I)),
    ("troubleshooting", re.compile(r"\b(?:troubleshoot\w*|error|failed|fails|workaround)\b", re.I)),
)
SHELVES = {
    "systems": tuple(kind for kind in catalog.KINDS if kind not in ("project", "practice")),
    "projects": ("project",),
    "practices": ("practice",),
}
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
SEARCH_LIMIT = 60


def section_key(item: dict[str, Any]) -> str | None:
    facet = item.get("facet")
    if facet in ("howto", "can_do", "lesson", "other", "decision", "rule"):
        headline = item.get("headline") or item["text"][:180]
        for key, pattern in TOPICS:
            if pattern.search(headline):
                return key
    return facet if facet in SECTION_TITLES else None


def _preview(item: dict[str, Any]) -> str:
    text = " ".join(item["text"].split())
    if len(text) <= 440:
        return text
    # Keep complete sentences where possible. A long command or table belongs with its source.
    excerpt = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text[:440])
    return " ".join(excerpt[:-1]) if len(excerpt) > 1 else item.get("headline") or text[:437].rsplit(" ", 1)[0] + "…"


def _relationship(text: str, name: str, other: str) -> str | None:
    subject = r"(?<![\w-])" + re.escape(name) + r"(?![\w-])"
    target = r"(?<![\w-])" + re.escape(other) + r"(?![\w-])"
    for left, verb, right, label in (
        (subject, r"(?:runs|is hosted) on", target, "Hosted on"),
        (target, r"(?:runs|is hosted) on", subject, "Hosts"),
        (subject, r"hosts", target, "Hosts"),
        (target, r"hosts", subject, "Hosted on"),
        (subject, r"uses", target, "Uses"),
        (target, r"uses", subject, "Used by"),
    ):
        if re.search(rf"(?:^|[.!?]\s+){left}\s+{verb}\s+{right}", text, re.I):
            return label
    return None


def guide(store: Store, system: dict[str, Any], records: list[dict[str, Any]],
          elsewhere: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Choose short passages and their sources from the active catalog, without a model call."""

    topics: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        if (key := section_key(record)) is not None:
            topics[key].append(record)
    questioned = store.open_question_record_ids()
    sections = []
    for key, title in SECTION_TITLES.items():
        candidates = topics.get(key, [])
        if not candidates:
            continue
        ordered = sorted(candidates, key=lambda item: (
            item["id"] not in questioned, item["verification"] in ("observed", "user_stated"),
            item["confirmed_at"] or item["created_at"],
        ), reverse=True)
        passages = []
        used = set()
        for source in ordered:
            text = _preview(source)
            if not text or text.casefold() in used:
                continue
            used.add(text.casefold())
            passages.append({
                "text": text, "source": catalog.memory_source(source), "questioned": source["id"] in questioned,
            })
            if len(passages) == 2:
                break
        if passages:
            sections.append({"id": key, "title": title, "passages": passages, "memory_count": len(candidates)})

    system_id = system["id"]
    names = {item["id"]: item["name"] for item in store.systems_list()}
    mentions: Counter[str] = Counter()
    examples = {}
    explicit: dict[str, tuple[str, str, str]] = {}
    for related_id, items in elsewhere.items():
        for item in items:
            other = item.get("system_id") if related_id == system_id else (
                related_id if item.get("system_id") == system_id else None
            )
            if other in names and other != system_id:
                mentions[other] += 1
                examples[other] = item["id"]
                if item["verification"] in ("observed", "user_stated") and item["id"] not in questioned:
                    label = _relationship(item["text"], system["name"], names[other])
                    date = item["confirmed_at"] or item["created_at"]
                    if label and (other not in explicit or date > explicit[other][2]):
                        explicit[other] = (label, item["id"], date)
    # Co-mentions still link to their evidence even when it cannot establish a specific relationship.
    related = []
    ordered_relations = sorted(mentions, key=lambda other: (other not in explicit, -mentions[other], names[other].casefold()))
    for other in ordered_relations[:8]:
        label, source, _ = explicit.get(other, ("Mentioned together", examples[other], ""))
        related.append({"id": other, "name": names[other], "source": source, "label": label})
    return {"sections": sections, "related": related}


def overview(store: Store, records: list[dict[str, Any]],
             elsewhere: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    result = catalog.overview(store, noted=records, elsewhere=elsewhere)
    themes: dict[str, set[str]] = defaultdict(set)
    filed: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        if system_id := record["system_id"]:
            if (key := section_key(record)) is not None:
                themes[system_id].add(key)
            filed[system_id].append(record)
    indexed = {system["id"]: system for system in store.systems_list()}
    mentions = inventory.service_mentions(indexed, elsewhere)
    questioned = store.open_question_record_ids()
    for area in result["areas"]:
        for entry in area["systems"]:
            system_id = entry["id"]
            entry["sections"] = [key for key in SECTION_TITLES if key in themes[system_id]]
            if inventory.applies(entry, area["area"]):
                facts = inventory.read(entry, filed[system_id], elsewhere.get(system_id, []), indexed, questioned, mentions)
                entry["inventory"] = {
                    "address": facts["address"], "addresses": facts["addresses"], "platform": facts["facts"].get("platform"),
                    "services": facts["services"], "roles": facts["roles"], "observed_on": facts["observed_on"],
                }
    result["library"] = True
    result["server_inventory"] = inventory.SERVER_AREA
    return result


def system_inventory(store: Store, system: dict[str, Any], records: list[dict[str, Any]],
                     elsewhere: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    if not inventory.applies(system, system["area"]):
        return None
    named = elsewhere.get(system["id"], [])
    systems = {entry["id"]: entry for entry in store.systems_list()}
    questioned = store.open_question_record_ids()
    result = inventory.read(system, records, named, systems, questioned, inventory.service_mentions(systems, elsewhere), work=True)
    evidence = {item["source"] for item in (*result["facts"].values(), *result["services"], *result["roles"], *result["work"])}
    if result["address"]:
        evidence.add(result["address"]["source"])
        evidence.update(item["source"] for item in result["address"]["alternatives"])
    for field in result["facts"].values():
        evidence.update(item["source"] for item in field["alternatives"])
    result["sources"] = [
        {"id": item["id"], "title": item["headline"] or item["text"][:120],
         "topic": section_key(item) or "other", "verification": item["verification"], "saved_at": item["created_at"]}
        for item in (*records, *(entry for entry in named if entry["id"] in evidence))
    ]
    return result


def _words(text: str) -> list[str]:
    return _WORD.findall(text.casefold())


def _matches(words: list[str], text: str) -> bool:
    indexed = _words(text)
    return bool(words) and all(any(part.startswith(word) for part in indexed) for word in words)


def _search_term(word: str) -> str | None:
    if len(word) >= 6 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    return fts_query(word)


def search(store: Store, overview: dict[str, Any], query: str, scope: str, match: str) -> dict[str, Any]:
    """Match titles and sections as well as the indexed, active supporting memories."""

    words = _words(query)
    kinds = SHELVES.get(scope)
    entries = {item["id"]: item for area in overview["areas"] for item in area["systems"]
               if kinds is None or item["kind"] in kinds}
    named = []
    sections = {}
    for system_id, entry in entries.items():
        title = " ".join([entry["name"], *entry["aliases"]])
        if match in ("all", "names") and _matches(words, title if match == "names" else title + " " + entry["summary"]):
            exact = _words(entry["name"]) == words or any(_words(alias) == words for alias in entry["aliases"])
            named.append({**entry, "exact": exact})
        if match in ("all", "sections"):
            for key in entry["sections"]:
                label = SECTION_TITLES[key]
                if _matches(words, f"{title} {label}") and any(_matches([word], label) for word in words):
                    sections[(system_id, key)] = {"entry": entry, "id": key, "title": label, "text": ""}
    named.sort(key=lambda item: not item["exact"])

    sources = []
    more_sources = False
    if match != "names" and words:
        # The existing FTS query builder escapes user terms. Require each word in the library search.
        terms = list(dict.fromkeys(term for word in words if (term := _search_term(word))))
        if terms:
            rows = store.search(" AND ".join(terms), project_id=None, scope="everywhere",
                                limit=SEARCH_LIMIT + 1, system_kinds=kinds)
            notes = store.notes_for([row.id for row, _ in rows])
            questioned = store.open_question_record_ids()
            if match in ("all", "sources"):
                more_sources = len(rows) > SEARCH_LIMIT
            for row, _ in rows[:SEARCH_LIMIT]:
                item = {**row.to_dict(), **notes.get(row.id, {})}
                if match in ("all", "sources"):
                    sources.append({
                        "id": row.id, "created_at": row.created_at, "verification": row.verification,
                        "headline": item.get("headline") or _preview(item),
                        "system_id": item.get("system_id"), "system_name": item.get("system_name"),
                        "questioned": row.id in questioned,
                    })
                system_id = item.get("system_id")
                if match in ("all", "sections") and system_id in entries and (key := section_key(item)):
                    group = sections.setdefault((system_id, key), {
                        "entry": entries[system_id], "id": key, "title": SECTION_TITLES[key], "text": "",
                    })
                    if not group["text"]:
                        group["text"] = _preview(item)
                        group["questioned"] = row.id in questioned
                        group["verification"] = row.verification
    ordered = sorted(sections.values(), key=lambda result: (
        not _matches(words, result["entry"]["name"] + " " + result["title"]),
        -sum(_matches([word], result["entry"]["name"]) for word in words),
    ))
    return {"entries": named, "sections": ordered, "sources": sources, "more_sources": more_sources}
