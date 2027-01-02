"""The final pass, which learns a settled stretch of a chat and decides what the quick pass learned from it.

While a chat goes on, the quick pass learns at each commit (or when asked)
from an excerpt, without knowing how the chat will end; what it saves is
provisional, and other chats see it at once. Once the chat has been quiet
for a while, or has ended, this pass reads the whole stretch since the last
one, in parts of at most ``PART_CHARACTERS``, each told how the stretch
ended. For each provisional memory it decides: confirm, correct, or retire;
and it adds what the quick pass missed. Then one call checks each memory
kept against the memories most like it: new, an update of one (merged),
or a repeat. Only the source-aware review decides lastingness and retirement.

Replayed on ten real chats (2026-10-13): 65% of the memories kept passed
every check, against 37% for learning at commits alone; the bad provisional
memories were mostly retired or corrected.
"""

from __future__ import annotations

import dataclasses
import re
import copy
from contextlib import nullcontext
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .. import journal
from ..commands import RULE_TAG
from ..memory import (PREFERENCE_TAG, PROVISIONAL_TAG, VERIFICATION_STRENGTH, Memory, _stem, in_users_words,
                      significant_words)
from ..quotes import nearly_quoted_in, quoted_in, short_quote_in
from ..store import RecordRow
from .dossier import Dossier, _render
from .extractor import render_input
from .extractor import ExtractionError
from .prompts import FINAL_CANDIDATES, FINAL_PROMPT, FINAL_SCHEMA, RECONCILE_PROMPT, RECONCILE_SCHEMA
from .transcripts import Session

PART_CHARACTERS = 150_000
ENDING_CHARACTERS = 10_000
NEAR_PER_PROVISIONAL = 5
NEAR_PER_CANDIDATE = 8
NEAR_ITEM_CHARACTERS = 300
# Reasons the final pass gives for retiring, as the journal and the news say them.
_RETIRED = {
    "overturned": "the chat later overturned it", "wrong": "the chat does not support it",
    "status": "a status, not lasting knowledge", "work record": "a record of the chat's own work",
    "repeat": "already known", "unresolved": "left unresolved", "not lasting": "not lasting",
}


@dataclass
class _Item:
    key: str
    candidate: dict[str, Any]
    record: RecordRow | None = None   # the provisional memory, for the quick pass's
    status: str = "pending"           # pending, deferred, confirmed, corrected, retired
    part: int | None = None           # where a correction or an addition was made
    reason: str = ""
    repeat_of: str = ""
    shown: set[str] = field(default_factory=set)
    corrected: bool = False
    disputed: str = ""                # the part of the original a correction named as wrong (its quote)
    compared: bool = False            # kept beside the active memory it was compared with (see ``_apply_all``)
    correction_of: str = ""           # the memory a correction said it repeats while adding to it (diagnostics only)
    repeat_path: str = "review"       # which decision called it a repeat, for ``_check_repeat``
    repeat_checks: list[dict[str, Any]] = field(default_factory=list)   # see ``_check_repeat``
    outcome: str = ""                 # what the pass did with it, as the report counts it
    outcome_ids: list[str] = field(default_factory=list)   # the memories that outcome names, saved one first


@dataclass
class Settled:
    calls: int = 0
    outcomes: Counter = field(default_factory=Counter)
    results: list[dict[str, Any]] = field(default_factory=list)
    usage: Counter = field(default_factory=Counter)


def needed_calls(parts: list[Dossier]) -> int:
    """The calls the final pass of these parts takes: one a part, and one to check what it keeps."""

    return len(parts) + 1


def ending_of(session: Session) -> str:
    """How the stretch ended: its closing messages (the user's, the agent's, and helper reports; not tool calls)."""

    entries, size = [], 0
    for event in reversed(session.events):
        entry, _user, _output = _render(event)
        if not entry or entry.startswith("[tool "):
            continue
        entries.append(entry)
        size += len(entry)
        if size >= ENDING_CHARACTERS:
            break
    return "".join(reversed(entries))[-(ENDING_CHARACTERS + 2_000):]


def settle(memory: Memory, extractor: Any, parts: list[Dossier], *, session: Session, run: str | None,
           on_call: Any = None, partial: bool = False, recovery: bool = False,
           review_start: tuple[int, int] | None = None, selected_ids: set[str] | None = None,
           extract_new: bool = True, before_apply: Any = None, after_apply: Any = None,
           apply_lock: Any = None, hold_undecided: bool = False) -> Settled:
    """The final pass over ``parts``, the settled stretch of ``session``; see the module's description.

    ``on_call`` is told of each model call as it is made, for the budget. An ``ExtractionError`` stops the pass
    before anything is changed, so a retry starts over. ``partial``: the parts are only the first slice of the
    stretch (it needs more calls than a day allows), so a provisional memory no part bore on stays provisional
    for the next slice, instead of standing. ``hold_undecided``: earlier passes of this stretch already left
    memories undecided repeatedly, so the provisional memories this pass leaves undecided are held for source
    review (they stay provisional and listed) and the rest of the stretch settles, instead of the whole stretch
    failing again (2026-11-13: one chat's final pass failed on every retry for two days). A pass that leaves
    memories undecided raises an ``ExtractionError`` whose ``undecided`` names them, so the learner can tell
    repeated indecision from other failures (review 2026-11-13).
    """

    from .learner import known_context
    from . import provenance

    report = Settled()
    session_id = parts[0].session_id if parts else session.session_id
    provisional = memory.store.tagged_active(PROVISIONAL_TAG, session=session_id) if session_id else []
    if recovery and session_id:
        # Failed old passes could already have removed the provisional tag. Revisit only learned,
        # non-authoritative records, leaving the user's choices and direct statements untouched.
        provisional = [record for record in memory.store.from_session(session_id, limit=100_000)
                       if record.source_agent == "learner" and record.verification != "user_stated"]
    mine = {record.id for record in provisional}
    if selected_ids is not None:
        provisional = [record for record in provisional if record.id in selected_ids]
        if {record.id for record in provisional} != selected_ids:
            raise ExtractionError("selected history records changed or are no longer provisional", attempted=False)
    candidates = []
    legacy_cache: dict = {}
    for record in provisional:
        source = provenance.locate_legacy(memory, record, session.path, legacy_cache)
        if source is None:
            provenance.hold(memory.store, record, "original source has not been located unambiguously")
            if selected_ids is not None or recovery:
                raise ExtractionError(f"source review is pending for {record.id}", attempted=False)
            continue
        if review_start is not None and tuple(source["end"]) <= review_start and selected_ids is None:
            provenance.hold(memory.store, record, "original source precedes established final progress")
            continue
        if not provenance.owned(source, parts):
            if provenance.intersects(source, parts):
                provenance.hold(memory.store, record, "complete original source window needs a bounded review")
            if selected_ids is not None:
                raise ExtractionError(f"selected record source is outside the approved snapshot: {record.id}", attempted=False)
            continue
        candidate = _as_candidate(memory, record)
        candidate["_source"] = source
        candidates.append((record, candidate))
    items = [_Item(f"p{number}", candidate, record) for number, (record, candidate) in enumerate(candidates, 1)]
    ending = ending_of(session)
    reviewing = callable(getattr(extractor, "run", None))
    schema, prompt = FINAL_SCHEMA, FINAL_PROMPT
    if not extract_new:
        schema = copy.deepcopy(FINAL_SCHEMA)
        schema["properties"]["memories"]["maxItems"] = 0
        prompt += ("\nThis is a selected-record historical audit. Review only the listed existing memories. "
                   "Return an empty memories list. Do not extract additions. A record's source range identifies "
                   "its original context; defer decisions until that context or a later outcome supports them.")
    for number, part in enumerate(parts):
        part.known = known_context(memory, part, exclude=mine)
        if reviewing:
            payload = _call(extractor, report, _final_input(memory, items, part, number, len(parts), ending, mine,
                                                            partial=partial),
                            schema, prompt, on_call)
            if not isinstance(payload.get("reviews"), list) or not isinstance(payload.get("memories"), list):
                raise ExtractionError("the final pass did not return reviews and memories lists", counted=True)
            reviews, memories = payload["reviews"], payload["memories"]
            if not extract_new and memories:
                raise ExtractionError("a selected-record audit may not extract new memories", counted=True)
            if any(not isinstance(item, dict) or item.get("action") not in
                   {"confirm", "correct", "retire", "not_here"} for item in reviews):
                raise ExtractionError("the final pass returned an invalid review decision", counted=True)
            ids = [str(item.get("id", "")).strip().strip("[]") for item in reviews]
            allowed = {item.key for item in items if item.record is not None and item.status != "retired"}
            if len(ids) != len(set(ids)) or any(key not in allowed for key in ids):
                raise ExtractionError("the final pass returned an unknown or repeated review id", counted=True)
        else:
            # An engine without a final pass (a stand-in): what it learns, with nothing to review.
            memories = _extract(extractor, report, part, on_call)
            reviews = []
        _review(items, reviews, number)
        for candidate in [item for item in memories if isinstance(item, dict)][:FINAL_CANDIDATES]:
            items.append(_Item(f"n{len(items) + 1}", candidate, status="added", part=number))
    undecided = [item for item in items if reviewing and item.status in ("pending", "deferred")]
    held_back: list[_Item] = []
    if undecided and hold_undecided and all(item.record is not None for item in undecided):
        held_back, undecided = undecided, []
        for item in held_back:
            item.status = "held"
    if undecided:
        keys = ", ".join(f"{item.key} ({item.record.id if item.record else 'new'}, {item.status})"
                         for item in undecided[:10])
        error = ExtractionError(f"the final pass left memories unreviewed: {keys}; its range remains pending",
                                counted=True)
        error.undecided = sorted(item.record.id for item in undecided if item.record is not None)
        raise error
    kept = [item for item in items if item.status in ("confirmed", "corrected", "added")]
    decisions: dict[int, dict[str, Any]] = {}
    shown: dict[int, list[RecordRow]] = {}
    if kept and reviewing:
        decisions, shown = _reconcile(memory, extractor, report, kept, mine, on_call)
    if not extract_new:
        # A history audit can retire/reconcile its selected records, but never
        # supersede an unrelated existing row through an "update" decision.
        decisions = {i: ({"action": "new"} if d.get("action") == "update" else d)
                     for i, d in decisions.items()}
    with apply_lock if apply_lock is not None else nullcontext():
        with memory.store.transaction():
            if before_apply is not None:
                before_apply()
            for item in held_back:
                provenance.hold(memory.store, item.record, "the final pass deferred its decision repeatedly")
                report.outcomes["held for source review"] += 1
            if (reviewing and extract_new and not partial and not recovery and selected_ids is None
                    and not held_back):
                from . import revisions

                # Update only dated, explicitly restated fields. Even a reviewer
                # discarding a version as status must not leave its predecessor.
                originals = [i.record for i in kept if i.corrected and i.record is not None]
                for change in revisions.revisions(memory, parts, originals):
                    target = revisions.apply(memory, change, run)
                    if target is not None:
                        report.outcomes["updated"] += 1
                        report.results.append({"outcome": "updated", "ids": [target.id, change.row.id],
                                               "text": target.text})
                        for item in items:
                            if item.record and item.record.id == target.id:
                                # The provisional text is now independently
                                # attested, even if the review called it status.
                                _confirm(memory, target)
                                item.status = "confirmed"
                            if item.record and item.record.id in (target.id, change.row.id):
                                item.outcome_ids = [target.id, change.row.id]
                                item.outcome = "updated"
            _apply(memory, items, kept, decisions, shown, parts, report, run)
            if after_apply is not None:
                after_apply(report)
    return report


def _as_candidate(memory: Memory, record: RecordRow) -> dict[str, Any]:
    """A provisional memory as the candidate it was, with the evidence the journal kept of it."""

    evidence = ""
    for event in memory.store.events(kinds=["candidate"], record_id=record.id, limit=5):
        if event["record_ids"][:1] == [record.id] and event["details"].get("evidence"):
            evidence = str(event["details"]["evidence"])
            break
    kind = "preference" if record.kind == "note" and "preference" in record.tags else record.kind
    return {"text": record.text, "kind": kind, "subjects": list(record.subjects), "scope": record.scope,
            "project": record.project_name or "", "evidence": evidence, "relation": "new", "known_id": ""}


def _call(extractor: Any, report: Settled, text: str, schema: dict[str, Any], prompt: str,
          on_call: Any) -> dict[str, Any]:
    try:
        answer = extractor.run(text, schema=schema, system_prompt=prompt)
    finally:
        report.usage.update(getattr(extractor, "last_usage", None) or {})
    _made(report, on_call)
    return answer


def _extract(extractor: Any, report: Settled, part: Dossier, on_call: Any) -> list[dict[str, Any]]:
    try:
        answer = extractor.extract(part)
    finally:
        report.usage.update(getattr(extractor, "last_usage", None) or {})
    _made(report, on_call)
    return answer


def _made(report: Settled, on_call: Any) -> None:
    """Count a call that answered; one that failed is counted by the caller, which knows whether it was the
    engine's fault (and then no call is blamed on anything)."""

    report.calls += 1
    if on_call is not None:
        on_call()


def _final_input(memory: Memory, items: list[_Item], part: Dossier, number: int, total: int, ending: str,
                 mine: set[str], *, partial: bool = False) -> str:
    living = [item for item in items if item.record is not None and item.status not in ("retired",)]
    lines = ["Provisional memories from this session (review each):" if living else
             "Provisional memories from this session: none."]
    for item in living:
        candidate = item.candidate
        place = candidate.get("scope") or ""
        if place == "project" and candidate.get("project"):
            place += f" {candidate['project']}"
        lines.append(f"- [{item.key}] {candidate.get('kind')} ({place}): {_line(candidate.get('text'))}")
        lines.append(f"    review so far: {item.status}")
        if candidate.get("evidence"):
            lines.append(f"    original evidence (session data): {_line(candidate['evidence'])[:1000]}")
        if source := candidate.get("_source"):
            from .provenance import intersects, owned
            coverage = "complete" if owned(source, [part]) else "partial" if intersects(source, [part]) else "not here"
            lines.append(f"    original context bytes/events: {source['start']} through {source['end']}; "
                         f"coverage in this part: {coverage}. Decide from that source or an explicit later outcome.")
        for _share, row in memory.nearest(_about(candidate), project_id=None, scope="everywhere",
                                          limit=NEAR_PER_PROVISIONAL, exclude=mine):
            item.shown.add(row.id)
            lines.append(f"    nearest existing [{row.id}] {row.kind} ({_where(row)}): "
                         f"{_line(row.text)[:NEAR_ITEM_CHARACTERS]}")
        item.shown.update(row.id for row in part.known)
    body = render_input(part).replace("Session excerpt:\n", f"Session, part {number + 1} of {total}:\n", 1)
    if not part.known:
        body = f"Session, part {number + 1} of {total}:\n" + body
    last = number == total - 1 and not partial   # a slice's last part is not the end (D-M3)
    tail = ("\n\nThis part is the end of the stretch." if last else
            "\n\nHow the stretch ended (its closing messages):\n" + ending)
    if last:
        waiting = ", ".join(item.key for item in living if item.status in ("pending", "deferred"))
        tail += (f"\nStill undecided before this part: {waiting or 'none'}. Review these explicitly. "
                 "A not_here decision leaves an in-range memory pending; it does not complete its review.")
    return "\n".join(lines) + "\n\n" + body + tail


def _review(items: list[_Item], reviews: list[Any], number: int) -> None:
    by_key = {item.key: item for item in items if item.record is not None}
    for review in reviews:
        if not isinstance(review, dict):
            continue
        item = by_key.get(str(review.get("id") or "").strip().strip("[]"))
        if item is None or item.status == "retired":
            continue
        action = review.get("action")
        if action == "retire" and item.corrected and (
                review.get("retire_reason") == "repeat" or
                (not review.get("retire_reason") and review.get("repeat_of"))):
            # A later part calling the correction a duplicate must not discard it before reconciliation.
            # The central check validates repeats/merges against the corrected text and its evidence.
            continue
        if action == "retire" and not _lasting_lesson(item, review):
            item.status, item.reason = "retired", str(review.get("retire_reason") or "")
            item.repeat_of = str(review.get("repeat_of") or "").strip().strip("[]")
            if item.repeat_of and not item.reason:
                item.reason = "repeat"
        elif action == "correct":
            item.candidate = _corrected(item.candidate, review)
            item.status, item.part = "corrected", number
            item.corrected = True
            item.disputed = str(review.get("disputed") or "").strip()
            item.correction_of = str(review.get("repeat_of") or "").strip().strip("[]")
        elif action in ("confirm", "retire"):
            if item.status != "corrected":
                item.status = "confirmed"
        elif action == "not_here" and item.status == "pending":
            item.status = "deferred"


def _lasting_lesson(item: _Item, review: dict[str, Any]) -> bool:
    """A tool's quirk is lasting: one retired as "not lasting" was among the good memories the replay lost."""

    return review.get("retire_reason") == "not lasting" and item.candidate.get("kind") == "lesson"


def _corrected(old: dict[str, Any], review: dict[str, Any]) -> dict[str, Any]:
    candidate = dict(old)
    for key in ("text", "kind", "scope", "project", "evidence"):
        if review.get(key):
            candidate[key] = review[key]
    if isinstance(review.get("subjects"), list) and review["subjects"]:
        candidate["subjects"] = review["subjects"]
    if candidate.get("scope") == "global":
        candidate["project"] = ""
    candidate["relation"], candidate["known_id"] = "new", ""
    return candidate


def _reconcile(memory: Memory, extractor: Any, report: Settled, kept: list[_Item], mine: set[str],
               on_call: Any) -> tuple[dict[int, dict[str, Any]], dict[int, list[RecordRow]]]:
    lines, shown = [], {}
    words = [_words(item.candidate) for item in kept]
    for index, item in enumerate(kept):
        candidate = item.candidate
        rows = [row for _share, row in memory.nearest(_about(candidate), project_id=None, scope="everywhere",
                                                       limit=NEAR_PER_CANDIDATE, exclude=mine)]
        shown[index] = rows
        project = f", project {candidate['project']}" if candidate.get("project") else ""
        lines.append(f"Candidate {index} ({candidate.get('kind')}, {candidate.get('scope')}{project}): "
                     f"{_line(candidate.get('text'))}")
        lines += [f"  - [{row.id}] {row.kind} ({_where(row)}): {_line(row.text)[:400]}" for row in rows]
        # An earlier candidate of this session saying much the same: a repeat of it names [c<index>]. The chat
        # learning itself again was most of the repeats (candidate review, C-M4).
        lines += [f"  - [c{other}] candidate {other} of this session: {_line(kept[other].candidate.get('text'))[:400]}"
                  for other in range(index) if _overlap(words[index], words[other]) >= CANDIDATE_OVERLAP]
        lines.append("")
    payload = _call(extractor, report, "\n".join(lines), RECONCILE_SCHEMA, RECONCILE_PROMPT, on_call)
    decisions = {}
    raw = payload.get("decisions")
    if not isinstance(raw, list):
        raise ExtractionError("the reconciliation did not return decisions", counted=True)
    for decision in raw:
        if (not isinstance(decision, dict) or type(decision.get("index")) is not int
                or decision["index"] not in range(len(kept)) or decision["index"] in decisions
                or decision.get("action") not in {"new", "update", "repeat"}):
            raise ExtractionError("the reconciliation returned an invalid decision", counted=True)
        index = decision["index"]
        earlier = _earlier_candidate(decision, index)
        if decision["action"] == "update" and earlier is not None:
            # Candidates have no durable record to update. Keep the original
            # statement and let the ordinary publication checks compare it.
            decision = {"action": "new"}
        decisions[index] = decision
        if decision["action"] in {"repeat", "update"}:
            if _shown(shown, decision) is None and not (
                    decision["action"] == "repeat" and earlier is not None):
                raise ExtractionError(f"the reconciliation referenced a memory it was not shown: candidate "
                                      f"{index}, action {decision['action']}, "
                                      f"target {str(decision.get('known_id') or '')[:100]}; its range remains pending",
                                      counted=True)
    if set(decisions) != set(range(len(kept))):
        raise ExtractionError("the reconciliation left a memory unchecked", counted=True)
    return decisions, shown


def _apply(memory: Memory, items: list[_Item], kept: list[_Item], decisions: dict[int, dict[str, Any]],
           shown: dict[int, list[RecordRow]], parts: list[Dossier], report: Settled, run: str | None) -> None:
    # One transaction: a store failure part-way changes nothing, and the retry starts over (C-L10).
    with memory.store.transaction():
        _apply_all(memory, items, kept, decisions, shown, parts, report, run)


def _apply_all(memory: Memory, items: list[_Item], kept: list[_Item], decisions: dict[int, dict[str, Any]],
               shown: dict[int, list[RecordRow]], parts: list[Dossier], report: Settled, run: str | None) -> None:
    from .learner import _missing_constraint, preference_match, publish_with_ids, result_text, validate

    standing: dict[int, str | None] = {}   # each kept candidate's memory that stands for it, once decided
    dispositions: dict[str, str] = {}

    def note(outcome: str, item: _Item, ids: list[str]) -> None:
        item.outcome, item.outcome_ids = outcome, list(ids)
        report.outcomes[outcome] += 1
        report.results.append({"outcome": outcome, "ids": ids, "text": result_text(outcome, item.candidate)})
        if ids:
            dispositions[ids[0]] = outcome

    def retire(item: _Item) -> bool:
        outcome = _retire(memory, item, run)
        note(outcome, item, [item.record.id])
        return outcome == "retired"

    for item in items:
        if item.correction_of and item.record is not None:
            # A correction that says it repeats a memory while adding to it: measured against that memory as it
            # is before anything changes here, and recorded; never acted on.
            item.repeat_path = "review correction"
            named, failed = _looked_up(memory, item.correction_of)
            _check_repeat(item, item.correction_of, named, shown=item.correction_of in item.shown,
                          text=str(item.candidate.get("text") or ""), failed=failed)
    siblings = {item.key: item for item in items if item.record is not None}
    repeats: list[tuple[_Item, _Item]] = []   # repeats of another provisional memory, decided after it is
    for item in items:
        if item.status == "retired" and item.record is not None:
            sibling = siblings.get(item.repeat_of)
            if item.reason == "repeat" and sibling is not None and sibling is not item:
                repeats.append((item, sibling))
                continue
            retire(item)
    for index, item in enumerate(kept):
        if item.outcome == "updated":
            standing[index] = item.outcome_ids[0]
            continue
        decision = decisions.get(index) or {"action": "new"}
        action = decision.get("action")
        if action not in {"new", "update", "repeat"}:
            raise ExtractionError("the reconciliation returned an invalid relationship decision", counted=True)
        denied_repeat = False
        earlier = _earlier_candidate(decision, index)
        if action == "repeat" and earlier is not None:
            target = _standing(memory, standing.get(earlier))
            row = memory.store.get(target) if target else None
            item.repeat_path = "reconcile earlier candidate"
            _check_repeat(item, f"c{earlier}", row, shown=True, text=str(item.candidate.get("text") or ""))
            if row is not None and _repeat_preserves(item.candidate, row, _dedup_record(item)):
                if item.record is not None and target != item.record.id:
                    item.reason, item.repeat_of = "repeat", target
                    item.shown.add(target)
                    changed = retire(item)
                    if not changed:
                        standing[index] = item.record.id
                        continue
                elif item.record is None:
                    note("rejected (repeat)", item, [])
                else:
                    _confirm(memory, item.record)
                    note("confirmed", item, [item.record.id])
                standing[index] = target
                continue
            # What it repeats did not stand: it is decided on its own (second candidate review, D-M5).
            decision, action = {"action": "new"}, "new"
            denied_repeat = True
        if action == "repeat":
            known = _shown(shown, decision, memory=memory, resolve=True)
            item.repeat_path = "reconcile"
            _check_repeat(item, str(decision.get("known_id") or "").strip().strip("[]"), known, shown=True,
                          text=str(item.candidate.get("text") or ""))
            if not _repeat_preserves(item.candidate, known, _dedup_record(item)):
                # An incomplete duplicate is ordinary knowledge, not permission to discard its details.
                decision, action = {"action": "new"}, "new"
                denied_repeat = True
            else:
                if item.record is not None:
                    item.reason = "repeat"
                    item.repeat_of = known.id if known is not None else ""
                    if known is not None:
                        item.shown.add(known.id)
                    changed = retire(item)
                    standing[index] = (known.id if known is not None else None) if changed else item.record.id
                else:
                    note("rejected (repeat)", item, [])
                    standing[index] = known.id if known is not None else None
                continue
        candidate = dict(item.candidate)
        if denied_repeat or (item.record is None and index in decisions):
            candidate.update(relation="new", known_id="")
        dossier = _dossier_for(candidate, item, parts)
        merge = False
        # A merge is a model's synthesis. It cannot speak for a user rule.
        if action == "update" and candidate.get("kind") != "rule":
            from .maintenance import keeps_everything

            known = _shown(shown, decision, memory=memory)
            merged_text = str(decision.get("text") or "").strip() or candidate.get("text")
            # A discarded update target cannot lend a model's additions any
            # authority. Keep the actual candidate and its provenance instead.
            # A tool rule is rewritten only from its lessons (``tool_rules``), never replaced by one more of them.
            if (known is not None and RULE_TAG not in known.tags
                    and not _missing_constraint(str(candidate.get("text") or ""), str(merged_text))
                    and not _missing_constraint(known.text, str(merged_text)) and
                    keeps_everything([str(candidate.get("text") or "")], str(merged_text))):
                dossier = dataclasses.replace(dossier, known=[*dossier.known, known])
                candidate.update(relation="updates", known_id=known.id, own_text=candidate.get("text"),
                                 text=merged_text)
                merge = True
        preference = item.record is not None and PREFERENCE_TAG in item.record.tags and not merge
        if preference and item.status == "corrected" and candidate.get("kind") == "rule":
            # Keep a verified rule correction on the ordinary publishing path.
            # remember can promote the existing record in place only while it
            # is active. A rejected promotion still gets the preference checks.
            checked, _ = validate(candidate, dossier)
            if checked and checked["kind"] == "rule" and checked["source"] == "user":
                preference = False
        if preference:
            candidate.update(kind="preference", relation="new", known_id="")
            # Only when the user said it again, changed it, or a rule holds it is there anything to do; otherwise it
            # stands as it is, under the id other chats were shown (second candidate review, D-L1).
            preference = item.status == "corrected" or preference_match(memory, candidate, dossier,
                                                                         exclude=item.record.id)
        if item.record is not None and item.status == "confirmed" and not merge and not preference:
            _confirm(memory, item.record)
            note("confirmed", item, [item.record.id])
            standing[index] = item.record.id
            continue
        if preference:
            # Out of the way while it is checked, so it is not taken for the preference it may repeat; one that
            # something already decided is left as it is (D-L3).
            if not memory.store.retire(item.record.id, reason="checked again by the final pass", now=memory.now()):
                standing[index] = _standing(memory, item.record.id)
                continue
            outcome, ids = publish_with_ids(memory, candidate, dossier, run=run)
            memory.store.restore(item.record.id, verification=item.record.verification, now=memory.now())
        else:
            outcome, ids = publish_with_ids(memory, candidate, dossier, run=run, merge=merge)
        if item.record is None:
            note(outcome, item, ids)
            standing[index] = ids[0] if ids and not outcome.startswith("rejected") else None
            continue
        if (not ids or outcome.startswith("rejected")) and item.status == "corrected":
            # The final pass found something wrong with it, and its correction did not pass the checks: neither
            # is kept, as in the tested design (the 2026-10-13 replay of the built code). Unless the memory is the
            # user's own words, which no verdict of the model's retires: it stands (review 2026-10-24, F-01).
            item.reason = "wrong"
            standing[index] = None if retire(item) else item.record.id
        elif not ids or outcome.startswith("rejected") or ids[0] == item.record.id:
            # A preference checked again and turned down for a reason of the checks' own stands as it was.
            _confirm(memory, item.record)
            note("confirmed", item, [item.record.id])
            standing[index] = item.record.id
        else:
            target = memory.store.get(ids[0])
            if item.status == "confirmed" and not _repeat_preserves(
                    {"text": item.record.text}, target, item.record):
                item.repeat_path = "publication"   # publishing it again found it already held by another memory
                _check_repeat(item, ids[0], target, shown=ids[0] in item.shown, text=item.record.text)
                _confirm(memory, item.record)
                item.compared = target is not None and target.status == "active"
                note("kept (repeat would lose details)", item, [item.record.id])
                standing[index] = item.record.id
                continue
            if (item.status == "corrected" and target is not None and _correction_loses(item, target) and
                    memory.may_supersede_checked(item.record, target, actor="learner", operation="correct",
                                                disputed=item.disputed)[1] == memory.DROPS_DETAILS):
                # A correction may change the detail it disputes, not drop the ones it does not: one that loses
                # an undisputed name, number or "not" is a rewording, and goes as a lossy merge does: the original
                # stands, no longer provisional, and the rewording stands beside it. No question: nothing
                # conflicts, one just says less (review 2026-10-24, F-07b). One the gate refuses anyway (the
                # user's words, weaker evidence) takes the gate's path below, with its question.
                _confirm(memory, item.record)
                item.compared = target.status == "active"
                if _missing_constraint(target.text, item.record.text) and item.disputed:
                    # An exception missing from the older wording can make
                    # the two instructions disagree. Surface both versions.
                    from .. import review
                    review.ask_conflict(memory, item.record, target)
                note("kept (correction would lose details)", item, [item.record.id, ids[0]])
                standing[index] = item.record.id
                continue
            replaced = memory.supersede_checked(item.record.id, ids[0], actor="learner", operation="correct",
                                                reason=f"the final pass corrected it as [{ids[0]}]",
                                                disputed=item.disputed)
            if replaced != memory.ALLOWED:
                # The user's own words, or better evidence than the correction has: it stands, no longer
                # provisional, and the correction stands beside it with a question for the user, never silently
                # over it (review 2026-10-24, F-01).
                from .. import review

                _confirm(memory, item.record)
                if target is not None and target.status == "active" and target.id != item.record.id:
                    review.ask_conflict(memory, item.record, target)
                note(f"kept ({replaced})", item, [item.record.id, ids[0]])
                standing[index] = item.record.id
                continue
            note("corrected" if outcome in ("saved", "saved with a question") else outcome, item, ids)
            standing[index] = ids[0]
    for item, sibling in repeats:
        # A repeat of a sibling points to what stands for the sibling. When nothing does, the sibling was found
        # wrong, overturned, or not lasting, and what repeats it goes the same way (the third replay, 2026-10-14:
        # a repeat of a memory retired as overturned came back as a work record).
        target = _standing(memory, sibling.record.id)
        # Measured against what stands for the sibling now, or the sibling as it now is when nothing does.
        # When nothing stands for it, the decision below compares with the sibling whatever became of it, and an
        # inactive sibling is no reason for it to refuse.
        item.repeat_path = "review sibling"
        now_row, failed = _looked_up(memory, target or sibling.record.id)
        _check_repeat(item, sibling.key, now_row, shown=True, text=_dedup_record(item).text,
                      require_active=target is not None, failed=failed)
        if target == item.record.id:
            _confirm(memory, item.record)
            note("confirmed", item, [item.record.id])
            continue
        if target and sibling.status == "confirmed" and target == sibling.record.id:
            combined = _combine_repair(memory, item, now_row)
            if combined:
                item.candidate = dict(item.candidate, text=combined.text)
                note("combined", item, [combined.id, item.record.id, target])
                continue
        item.repeat_of = target or ""
        # If the reviewer corrected a sibling after identifying a shorter
        # copy, compare against the same correction, not the stale value.
        if (target and sibling.corrected and now_row and sibling.disputed
                and item.record.verification == "unverified"
                and item.record.text.endswith(".")
                and sibling.record.text.startswith(item.record.text + " ")
                and sibling.disputed in item.record.text
                and re.split(r"\b\d+\b", sibling.record.text) == re.split(r"\b\d+\b", now_row.text)
                and not memory.correction_drops(sibling.record, now_row.text)
                and not memory.correction_drops(item.record, now_row.text, disputed=sibling.disputed)
                and (item.record.project_id, item.record.scope) == (now_row.project_id, now_row.scope)):
            item.corrected, item.disputed = True, sibling.disputed
            item.candidate = dict(sibling.candidate, text=now_row.text)
        if target is None:
            source = _dedup_record(item)
            if not _repeat_preserves({"text": source.text}, _dedup_record(sibling), source,
                                     require_active=False):
                _confirm(memory, item.record)
                note("kept (repeat would lose details)", item, [item.record.id])
                continue
            item.reason = sibling.reason or "repeat"
        else:
            item.shown.add(target)
        retire(item)
    if shown:
        # What was checked against its nearest memories needs no maintenance review until it changes.
        from .maintenance import mark_reviewed

        checked = {result["ids"][0] for result in report.results
                   if result["ids"] and result["outcome"] in ("confirmed", "corrected", "saved", "updated")}
        mark_reviewed(memory, [record for record in map(memory.store.get, sorted(checked)) if record])
    # A near-repeat or a lossy correction kept beside the memory it was just compared with has had the review
    # maintenance would give it. Reviewed again, such near-repeats changed 18 times in 679 (2.7%, 2026-11-29 to
    # 12-06), and the second review put maintenance about 80 first reviews a day behind. Both stand as they are
    # until either changes or the monthly rotation comes round.
    compared = sorted({item.record.id for item in items if item.compared and item.record is not None})
    if compared:
        from .maintenance import mark_reviewed

        mark_reviewed(memory, [record for record in map(memory.store.get, compared) if record])
    _record_repeat_checks(memory, items, run=run, session=parts[0].session_id if parts else None)
    _record_correction_checks(memory, items, run=run, session=parts[0].session_id if parts else None)
    from .maintenance import record_review_dispositions

    records = [(record, outcome) for record_id, outcome in dispositions.items()
               if (record := memory.store.get(record_id)) is not None]
    record_review_dispositions(memory, records, source="final learning", run=run,
                               session=parts[0].session_id if parts else None)


def _standing(memory: Memory, record_id: str | None) -> str | None:
    """The active memory that stands for ``record_id``: itself, or what replaced it, through any number of steps."""

    seen: set[str] = set()
    record = memory.store.get(record_id) if record_id else None
    while record is not None and record.status == "superseded" and record.superseded_by and record.id not in seen:
        seen.add(record.id)
        record = memory.store.get(record.superseded_by)
    return record.id if record is not None and record.status == "active" else None


def _shown(shown: dict[int, list[RecordRow]], decision: dict[str, Any], *,
           memory: Memory | None = None, resolve: bool = False) -> RecordRow | None:
    """Only existing memories actually rendered in this reconciliation call are referenceable.

    Candidate blocks share one input context. During application, refresh the row: an earlier
    candidate may already have changed it. Repeats may follow a replacement; updates require the
    named row itself to remain active. Neither lookup imports prior final-pass context.
    """
    known_id = str(decision.get("known_id") or "").strip().strip("[]")
    for rows in shown.values():
        for row in rows:
            if row.id == known_id and row.status == "active":
                if memory is None:
                    return row
                current_id = _standing(memory, row.id) if resolve else row.id
                current = memory.store.get(current_id) if current_id else None
                return current if current is not None and current.status == "active" else None
    return None


def _dossier_for(candidate: dict[str, Any], item: _Item, parts: list[Dossier]) -> Dossier:
    """The part whose text holds the candidate's evidence, so the checks see where it came from."""

    evidence = _line(candidate.get("evidence"))
    preferred = [parts[item.part]] if item.part is not None and item.part < len(parts) else []
    from .provenance import intersects
    source = item.candidate.get("_source")
    owned = [d for d in parts if source and intersects(source, [d])]
    order = [*preferred, *owned, *parts] if item.corrected else [*owned, *preferred, *parts]
    for dossier in order:
        if evidence and _shows(evidence, dossier):
            return dossier
    return preferred[0] if preferred else parts[0]


def _confirm(memory: Memory, record: RecordRow, *, unchecked_promotion: bool = False) -> None:
    with memory.store.transaction():
        current = memory.store.get(record.id)
        if current is None or PROVISIONAL_TAG not in current.tags:
            return
        remove = {PROVISIONAL_TAG}
        if current.kind == "rule":
            remove.add(PREFERENCE_TAG)
        memory.store.set_tags(record.id, [tag for tag in current.tags if tag not in remove], now=memory.now())
        from .provenance import release
        release(memory.store, record.id)
        if unchecked_promotion:
            from .maintenance import record_review_dispositions

            record_review_dispositions(memory, [(current, "promoted without final review")],
                                       source="provisional promotion", session=current.source_session)


def _combine_repair(memory: Memory, item: _Item, target: RecordRow | None) -> RecordRow | None:
    """A reviewer identified a repeated repair, but its diagnosis has extra words.

    Keep both the explanation and the ordered steps in a single searchable
    procedure, retaining both original records. Never collapse two different
    commands, an exception, or a user's choice into a generic remedy.
    """
    from .maintenance import COMBINED_CHARACTERS, keeps_everything
    from ..memory import _content_hash, MemoryInputError

    copy = memory.store.get(item.record.id)
    if (not copy or not target or item.corrected or copy.status != "active" or target.status != "active"
            or {copy.kind, target.kind} != {"lesson", "procedure"}
            or copy.verification != "unverified" or target.verification != "unverified"
            or not copy.source_session or copy.source_session != target.source_session
            or (copy.scope, copy.project_id) != (target.scope, target.project_id)
            or set(copy.tags) != {PROVISIONAL_TAG} or target.tags
            or {copy.id, target.id} & memory.store.open_question_record_ids()):
        return None
    lesson, steps = (copy, target) if copy.kind == "lesson" else (target, copy)
    commands = set(re.findall(r"`([^`]+)`", steps.text))
    errors = re.findall(r'\bERROR[: ]+([\w -]+)', steps.text, re.I)
    if (not errors or not all(error.strip().lower() in lesson.text.lower() for error in errors)
            or len(commands) < 2 or commands != set(re.findall(r"`([^`]+)`", lesson.text))
            or not re.search(r"\b(?:error|fails?|failures?)\b", steps.text, re.I)
            or not re.search(r"\b(?:error|fails?|failures?)\b", lesson.text, re.I)
            or _overlap(significant_words(lesson.text), significant_words(steps.text)) < 0.5
            or re.search(r"\b(?:except|unless|only|never|must|instead|not|without)\b", lesson.text + " " + steps.text, re.I)):
        return None
    # The diagnostic and recovery are complementary. Don't invent a
    # paraphrase to get the duplicate past the ordinary loss checks.
    combined = lesson.text + " " + steps.text
    subjects = list(dict.fromkeys((*steps.subjects, *lesson.subjects)))
    if (len(combined) > COMBINED_CHARACTERS or len(subjects) > 8
            or not keeps_everything([lesson.text, steps.text], combined)
            or memory.store.find_active_duplicate(_content_hash(combined, steps.scope, steps.project_id),
                                                  text=combined)):
        return None
    project = memory.stored_project(steps.project_id) if steps.project_id else None
    dates = [r.confirmed_at for r in (steps, lesson) if r.confirmed_at]
    try:
        holder = memory.remember(combined, kind="procedure", subjects=subjects, scope=steps.scope,
                                 project=project, detect_project=False, session=steps.source_session,
                                 evidence_at=max(dates) if dates else None, undated=not dates).record
    except MemoryInputError:
        return None
    for row in (steps, lesson):
        if memory.supersede_checked(row.id, holder.id, actor="learner", operation="combine",
                                    reason="Same failure and recovery in this session") != memory.ALLOWED:
            raise ExtractionError("the repair records changed during review", counted=True)
    from .provenance import release
    release(memory.store, copy.id)
    return holder


def _repeat_preserves(candidate: dict[str, Any], target: RecordRow | None, record: RecordRow | None = None,
                      *, require_active: bool = True) -> bool:
    """All duplicate paths use the same conservative detail and authority gates as upkeep."""
    from .maintenance import keeps_everything, may_merge

    if target is None or (require_active and target.status != "active"):
        return False
    if candidate.get("kind") == "rule" and target.kind != "rule":
        return False
    if record is not None:
        if VERIFICATION_STRENGTH[record.verification] > VERIFICATION_STRENGTH[target.verification]:
            return False
        if (record.kind == "rule" and target.kind != "rule") or not may_merge(record, target):
            return False
    return keeps_everything([str(candidate.get("text") or "")], target.text, minimum_word_share=1.0)


# Shadow measurement only: the fold the 2026-12-15 study found cleanest on proxy pairs (every hard detail of the
# repeat in its target, and 90% of its words), which no decision uses (``_check_repeat``).
SHADOW_WORD_SHARE = 0.9
# What a decision may name: a memory id, or a key of this pass (p1, n2, c0).
_REFERENCE = re.compile(r"k-[0-9a-f]{10}|[pnc][0-9]{1,4}")


def _check_repeat(item: _Item, named: str, target: RecordRow | None, *, shown: bool, text: str,
                  require_active: bool = True, failed: str | None = None) -> None:
    """Note, for the journal, a decision that called ``item`` a repeat of ``named``: what it resolved to and what
    each repeat check found, without any memory's text. Nothing is decided here.

    Measured because the journal could not say which memory a kept near-repeat repeated, nor why it was kept
    (2026-12-16: 1,864 kept beside what they repeat in 17 days, 1,822 still active), so neither a cleanup nor a
    change to the checks could be measured on real pairs. Recorded by ``_record_repeat_checks`` once the item's
    outcome is known. A measurement never stops the pass: a check that fails is noted as failed."""

    # The reference is the model's own words: only a well-formed id or key is kept, never other text.
    named = named.strip()
    entry: dict[str, Any] = {"path": item.repeat_path,
                             "named": named if _REFERENCE.fullmatch(named) else ("" if not named else "invalid"),
                             "shown": shown, "target": target.id if target is not None else None}
    if failed:
        entry["failed"] = failed   # the lookup failed: not the same as finding no target
        item.repeat_checks.append(entry)
        return
    try:
        _measure_repeat(entry, item, target, shown=shown, text=text, require_active=require_active)
    except Exception as exc:   # diagnostics only
        entry["failed"] = type(exc).__name__
    item.repeat_checks.append(entry)


def _looked_up(memory: Memory, record_id: str) -> tuple[RecordRow | None, str | None]:
    """A record for a measurement, and the error's name when looking it up failed."""

    try:
        return memory.store.get(record_id), None
    except Exception as exc:   # diagnostics only
        return None, type(exc).__name__


def _measure_repeat(entry: dict[str, Any], item: _Item, target: RecordRow | None, *, shown: bool, text: str,
                    require_active: bool) -> None:
    from .maintenance import _share_kept, keeps_everything, may_merge, member_key

    record = _dedup_record(item)
    if target is None:
        entry["refused"] = ["no target"]
        return
    entry.update(target_version=member_key(target), target_status=target.status)
    hard = keeps_everything([text], target.text, minimum_word_share=0.0)
    share = round(_share_kept(text, {_stem(word) for word in significant_words(target.text)}), 3)
    refused = []
    if require_active and target.status != "active":
        refused.append("target not active")
    if not shown:
        refused.append("target not shown")
    if record is not None and target.id == record.id:
        refused.append("itself")
    if record is not None:
        if VERIFICATION_STRENGTH[record.verification] > VERIFICATION_STRENGTH[target.verification]:
            refused.append("stronger evidence than the target")
        if record.kind == "rule" and target.kind != "rule":
            refused.append("a rule")
        if not may_merge(record, target):
            refused.append("not mergeable")
        same_filing = (record.scope, record.project_id) == (target.scope, target.project_id)
        same_kind = record.kind == target.kind
        # Anything the user stated, not only a choice in the user's own words: never a candidate for a fold here.
        users = any(row.verification == "user_stated" or in_users_words(row) for row in (record, target))
    else:
        same_filing = same_kind = users = None   # a candidate with no record yet: only its text is compared
    if not hard:
        refused.append("hard details missing")
    if share < 1.0:
        refused.append("words missing")
    entry.update(hard_details_kept=hard, word_share=share, same_filing=same_filing, same_kind=same_kind,
                 users_words=users, refused=refused)
    # The study's rule as it measured it: every hard detail, 90% of the words, the same kind, scope and project.
    entry["shadow_fold"] = bool(
        hard and share >= SHADOW_WORD_SHARE and same_filing and same_kind and not users and shown
        and record is not None
        and target.id != record.id and target.status == "active"
        and not {"stronger evidence than the target", "a rule"} & set(refused))


def _record_repeat_checks(memory: Memory, items: list[_Item], *, run: str | None, session: str | None) -> None:
    """Journal each repeat check with the outcome of the item it was made for (``_check_repeat``)."""

    for item in items:
        for entry in item.repeat_checks:
            if item.record is not None:
                own = item.record.id
            else:   # a candidate saved by this pass: the memory it was saved as, when it was
                own = next((record_id for record_id in item.outcome_ids[:1] if record_id != entry.get("target")), "")
            ids = [own, entry.get("target") or ""]
            journal.record(memory.store, "repeat_check", "Checked a repeat", outcome=item.outcome or item.status,
                           agent=memory.agent, project_id=item.record.project_id if item.record else None,
                           session=session, run=run, record_ids=ids, details=entry, at=memory.now())


def _record_correction_checks(memory: Memory, items: list[_Item], *, run: str | None, session: str | None) -> None:
    """Journal both sides of each refused correction, the original first, by id and version and without any text.

    The review disposition names the original only, so the pair could not be followed: maintenance met the two again
    as strangers (2026-12-26). The other side is the memory the correction was saved as, or the known memory that
    holds it. Nothing is decided here, and a measurement never stops the pass."""

    from .maintenance import member_key

    for item in items:
        if item.record is None or not item.corrected or not item.outcome.startswith("kept ("):
            continue
        beside = item.outcome_ids[1:2] or [entry["target"] for entry in item.repeat_checks[-1:] if entry.get("target")]
        details: dict[str, Any] = {"saved": len(item.outcome_ids) > 1}
        for side, record_id in (("original", item.record.id), ("correction", beside[0] if beside else "")):
            row, failed = _looked_up(memory, record_id) if record_id else (None, None)
            details[side] = {"version": member_key(row), "status": row.status} if row is not None else None
            if failed:
                details["failed"] = failed
        journal.record(memory.store, "correction_check", "Checked a correction", outcome=item.outcome,
                       agent=memory.agent, project_id=item.record.project_id, session=session, run=run,
                       record_ids=[item.record.id, *beside], details=details, at=memory.now())


def _correction_loses(item: _Item, target: RecordRow | None) -> bool:
    """Whether the memory standing for a corrected one (``target``) drops a hard detail of the original that the
    review did not name as wrong: a name, number or polarity word of the original missing from the target and
    not in the review's ``disputed`` quote. A correction keeps every detail it does not dispute (review
    2026-10-24, F-07b); significant words are not counted, since a correction may reword what it keeps."""
    if item.record is None or target is None:
        return False
    return bool(Memory.correction_drops(item.record, target.text, disputed=item.disputed))


def _dedup_record(item: _Item) -> RecordRow | None:
    """An explicit correction changes the statement being deduplicated, not its evidence strength."""
    if item.record is None or not item.corrected:
        return item.record
    return dataclasses.replace(item.record, text=str(item.candidate.get("text") or ""))


def _retire(memory: Memory, item: _Item, run: str | None) -> str:
    """Retire a provisional memory as the review decided, through the one gate every retirement passes
    (``Memory.retire_checked``, ``Memory.supersede_checked``). Returns the outcome as the report counts it:
    "retired", or "kept (...)" with why it stands instead, no longer provisional."""

    record = item.record
    assert record is not None
    if not item.reason and not item.repeat_of:
        raise ExtractionError(f"the final review gave no retirement reason for {record.id}; its range remains pending",
                              counted=True)
    why = _RETIRED.get(item.reason, item.reason or "not kept")
    now = memory.now()
    target_id = _standing(memory, item.repeat_of) if item.repeat_of else None
    target = memory.store.get(target_id) if target_id else None
    source = _dedup_record(item)
    if item.reason == "repeat" and not item.repeat_checks:
        _check_repeat(item, item.repeat_of, target, shown=item.repeat_of in item.shown, text=source.text)
    if item.reason == "repeat" and (item.repeat_of not in item.shown or target_id == record.id or
            not _repeat_preserves({"text": source.text}, target, source)):
        if item.corrected:
            raise ExtractionError(f"the corrected memory {record.id} has no safe duplicate target; its range remains pending",
                                  counted=True)
        _confirm(memory, record)
        # Compared only when the review was shown what it called this a repeat of, and that still stands.
        item.compared = (item.repeat_of in item.shown and target is not None and target.status == "active"
                         and target_id != record.id)
        return "kept (repeat would lose details)"
    if item.reason == "repeat" and item.corrected and _correction_loses(item, target):
        # The known memory holds the corrected text, but not every undisputed detail of the original: the
        # correction was a rewording, and the original stands (review 2026-10-24, F-07b).
        _confirm(memory, record)
        item.compared = target is not None and target.status == "active" and target.id != record.id
        return "kept (correction would lose details)"
    with memory.store.transaction():
        if item.reason == "repeat" and target is not None and target.status == "active" and target.id != record.id:
            # A corrected memory's details were judged above against its corrected text (``_dedup_record``); the
            # gate's detail check would read the wrong original, so it goes as the correction it is.
            done = memory.supersede_checked(record.id, target.id, actor="learner",
                                            operation="correct" if item.corrected else "repeat",
                                            reason=f"the final pass found it {why} [{target.id}]",
                                            disputed=item.disputed if item.corrected else None)
        else:
            done = memory.retire_checked(record.id, actor="learner", reason=f"the final pass retired it ({why})")
        if done != memory.ALLOWED:
            # The user's own words (a decision, a preference, a requirement) are never retired on the model's
            # verdict: the memory stands, no longer provisional (review 2026-10-24, F-01).
            _confirm(memory, record)
            return f"kept ({done})"
    journal.record(memory.store, "candidate", record.text, outcome="retired", agent=memory.agent,
                   project_id=record.project_id, session=record.source_session, run=run, record_ids=[record.id],
                   details={"result": "retired by the final pass", "reason": why}, at=now)
    return "retired"


# Two candidates of one pass this alike are shown to the check side by side.
CANDIDATE_OVERLAP = 0.5


def _words(candidate: dict[str, Any]) -> set[str]:
    return set(significant_words(_about(candidate)))


def _overlap(first: set[str], second: set[str]) -> float:
    return len(first & second) / min(len(first), len(second)) if first and second else 0.0


def _earlier_candidate(decision: dict[str, Any], index: int) -> int | None:
    """The earlier candidate a "repeat" names as [c<n>], if it names one."""

    known_id = str(decision.get("known_id") or "").strip().strip("[]")
    if known_id.startswith("c") and known_id[1:].isdigit() and int(known_id[1:]) < index:
        return int(known_id[1:])
    return None


def _in_parts(candidate: dict[str, Any], parts: list[Dossier]) -> bool:
    """Whether the stretch shows the evidence of ``candidate``: a memory whose evidence is not known counts."""

    from .provenance import intersects
    if candidate.get("_source"):
        from .provenance import owned
        return owned(candidate["_source"], parts)
    evidence = _line(candidate.get("evidence"))
    if not evidence:
        return True
    return any(_shows(evidence, part) for part in parts)


def _shows(evidence: str, part: Dossier) -> bool:
    """Whether ``part`` holds ``evidence``, by the same quote tests ``learner.validate`` uses (D-M1)."""

    body = [part.text[part.body_start:]]
    return quoted_in(evidence, body) or nearly_quoted_in(evidence, body) or short_quote_in(evidence, body)


def _about(candidate: dict[str, Any]) -> str:
    return " ".join([str(candidate.get("text") or ""), *(str(item) for item in candidate.get("subjects") or [])])


def _where(row: RecordRow) -> str:
    return "global" if row.scope == "global" else f"project {row.project_name or row.project_id}"


def _line(text: object) -> str:
    return " ".join(str(text or "").split())



# A provisional memory whose chat never got its final pass (learning turned off, the log removed) stands as the
# quick pass saved it after this long.
PROVISIONAL_DAYS = 7


def confirm_session(memory: Memory, session_id: str | None) -> int:
    """Let what the quick pass saved from ``session_id`` stand, as it is; returns how many."""

    if not session_id:
        return 0
    records = memory.store.tagged_active(PROVISIONAL_TAG, session=session_id)
    from .provenance import held
    from .state import LearnerState
    state = LearnerState()
    ready = [record for record in records if not held(memory.store, record, state=state)]
    for record in ready:
        _confirm(memory, record, unchecked_promotion=True)
    return len(ready)


def confirm_stale(memory: Memory, *, now: datetime, mine_only: bool = False,
                  exclude_sessions: set[str] | None = None) -> int:
    """Let provisional memories older than ``PROVISIONAL_DAYS`` stand: their chat will not be settled. With
    ``mine_only``, only those this computer learned."""

    from ..store import computer_name
    from .provenance import held
    from .state import LearnerState

    cutoff = (now - timedelta(days=PROVISIONAL_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    here = computer_name()
    state = LearnerState()
    stale = [record for record in memory.store.tagged_active(PROVISIONAL_TAG) if record.created_at < cutoff
             and record.source_session not in (exclude_sessions or set())
             and (not mine_only or record.source_computer in (None, "", here))
             and not held(memory.store, record, state=state)]
    for record in stale:
        _confirm(memory, record, unchecked_promotion=True)
    return len(stale)
