"""Narrow, dated scalar corrections in a completed session.

A synthesized merge cannot inherit the user's authority. Instead, when both
sides identify the same field, edit just its value in the prior statement.
Never infer an edit from tool output, a model's choice of target or a number
alone. Unsupported constructions stay on the ordinary evidence path.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..corrections import Edit, _patch
from ..memory import DISPUTED_TAG, PROVISIONAL_TAG, Memory, MemoryInputError
from ..store import RecordRow
from .dossier import Dossier

# Match whole clauses, not "if ...", "do not ...", examples or dry runs.
_SUBJECT = r"[\w-]+(?: [\w-]+){0,5}"
_FIELDS = (
    (rf"(?:The )?(?:final|corrected) (?P<topic>{_SUBJECT}) (?P<field>port|timeout|interval|limit) is (?P<value>\d+)",
     r"^(.+?) (?:uses |has )?{field} (?P<old>\d+)(?: on [\w.-]+ only)?(?:\. |[.]?$)"),
    (rf"(?P<topic>{_SUBJECT}) (?:stays|remains) (?:on )?(?P<value>v\d+(?:\.\d+)*)",
     r"^(.+?) (?:uses|runs|is on|stays|remains) (?P<old>v\d+(?:\.\d+)*)(?:\. |[.]?$)"),
    (rf"Correction to the (?P<topic>{_SUBJECT}) policy, (?:retain|keep) (?P<value>\d+) (?P<field>\w+s)(?: now)?",
     r"^(.+?) (?:stay|live|are|reside) (?:in|under) \S+\. (?:Keep|Retain) (?P<old>\d+) {field}(?:\. |[.]?$)"),
    (rf"(?:Correct|Change|Set) (?:the )?(?P<topic>{_SUBJECT}) (?P<field>port|timeout|interval|limit) to (?P<value>\d+)",
     r"^(.+?) (?:uses |has )?{field} (?P<old>\d+)(?: on [\w.-]+ only)?(?:\. |[.]?$)"),
)
_LIMIT = re.compile(rf"Correct the ({_SUBJECT}) (?:cap|limit) to (\d+) (\w+) instead of (\d+)", re.I)


@dataclass(frozen=True)
class Revision:
    row: RecordRow
    edit: Edit
    part: Dossier
    at: str


def _subject(text: str, project: str) -> str:
    return text.casefold().removeprefix(project.casefold() + " ")


def _edit(row: RecordRow, sentence: str, part: Dossier, parts: list[Dossier]) -> Edit | None:
    from .learner import _moment
    project = part.project.name
    for pattern, previous in _FIELDS:
        change = re.fullmatch(pattern, sentence, re.I)
        if not change:
            continue
        field = change.groupdict().get("field", "")
        old = re.match(previous.format(field=re.escape(field)), row.text, re.I)
        if not old:
            continue
        topic = _subject(change["topic"], project)
        if _subject(old[1], project) not in (topic, topic + "s" if "policy," in sentence.lower() else topic):
            continue
        if re.search(r"\b(?:not|never|if|unless|except|until|test only|dry.run)\b", old[1], re.I):
            continue
        return Edit(old["old"], change["value"], sentence)
    # A short limit can omit the subject if the original user message
    # supplies it and the later message explicitly names the old value.
    cap = _LIMIT.fullmatch(sentence)
    if cap and PROVISIONAL_TAG in row.tags and row.source_session == part.session_id:
        topic, value, unit, old = cap.groups()
        limit = re.fullmatch(rf"Limit ([\w-]+) to {old} {re.escape(unit)}[.]", row.text, re.I)
        if limit and any(message.startswith(f"For {topic} {limit[1]} ") and message.endswith(". " + row.text)
                         for source in parts if source.project == part.project and not source.from_documents
                         for message, stamp in zip(source.user_texts, source.user_times)
                         if _moment(stamp) == _moment(row.confirmed_at)):
            return Edit(old, value, sentence)
    return None


def revisions(memory: Memory, parts: list[Dossier], provisional: list[RecordRow]) -> list[Revision]:
    from .learner import _ONE_OFF, _RULE_CONDITION, _last_said, _moment, _not_typed, _sentence_spans

    # Restrict automatic repair to the closing user turn. An earlier
    # instruction could be withdrawn in words we do not recognize.
    found = {}
    part = next((part for part in reversed(parts) if part.user_texts), None)
    if (not part or not part.project or part.from_documents
            or len(part.user_times) != len(part.user_texts)):
        return []
    message, at = part.user_texts[-1], part.user_times[-1]
    when = _moment(at)
    # A separate sentence can limit the preceding change. A scalar patch
    # cannot preserve such a qualification, even if the number is exact.
    if not when or _not_typed(message) or _ONE_OFF.search(message) or _RULE_CONDITION.search(message):
        return []
    if re.search(
            r"\?|--dry-run|\b(?:hypothetical|example|pretend|instead try|for now|if|unless|until|"
            r"cancel|disregard|scratch that|not final|do not change)\b", message, re.I):
        return []
    rows = [row for row in [*part.known, *provisional]
            if row.project_id == part.project.id and row.scope == "project" and row.kind != "rule"
            and row.verification == "user_stated" and DISPUTED_TAG not in row.tags
            and (PROVISIONAL_TAG not in row.tags or row in provisional)]
    for start, end in _sentence_spans(message):
        sentence = message[start:end].strip().rstrip(".!")
        if not re.search(r"\d", sentence):
            continue
        matches = [(row, edit) for row in rows if (edit := _edit(row, sentence, part, parts))]
        if len(matches) != 1:
            continue
        row, edit = matches[0]
        last = max(filter(None, [_moment(row.confirmed_at), _last_said(memory, row)]), default=None)
        if not last or when <= last:
            continue
        if row.id in found:
            return []
        found[row.id] = Revision(row, edit, part, at)
    return [change for change in found.values() if change.edit.old != change.edit.new]


def apply(memory: Memory, change: Revision, run: str | None) -> RecordRow | None:
    from .learner import _record_candidate
    from .provenance import release

    row, edit, part = change.row, change.edit, change.part
    current = memory.store.get(row.id)
    if (current != row or current.write_revision != row.write_revision
            or row.id in memory.store.open_question_record_ids()):
        return None
    try:
        text = _patch(row.text, (edit,))
    except MemoryInputError:
        return None
    if memory.correction_drops(row, text, disputed=edit.old):
        return None
    from ..memory import _content_hash
    existing = memory.store.find_active_duplicate(_content_hash(text, row.scope, row.project_id), text=text)
    if existing and (existing.kind != row.kind or existing.text != text
                     or existing.id in memory.store.open_question_record_ids()
                     or (PROVISIONAL_TAG in existing.tags and existing.source_session != part.session_id)):
        return None
    # The user supplied both the original statement and this exact edit.
    # Never promote an inferred composite or a model's additional claims.
    result = memory.remember(text, kind=row.kind, subjects=row.subjects, tags=row.tags,
                             scope=row.scope, project=part.project, source="user",
                             session=part.session_id, evidence_at=change.at)
    target = result.record
    if memory.supersede_checked(row.id, target.id, actor="learner", operation="correct",
                                disputed=edit.old, reason="User correction: " + edit.evidence) != memory.ALLOWED:
        raise MemoryInputError("The corrected memory no longer matches its original.")
    if PROVISIONAL_TAG in row.tags:
        release(memory.store, row.id)
    _record_candidate(memory, dict(text=text, kind=row.kind, scope=row.scope, subjects=list(row.subjects),
                                   evidence=edit.evidence, relation="updates", known_id=row.id),
                      part, "updated", [target.id, row.id], run)
    return target
