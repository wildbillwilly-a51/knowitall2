"""Apply narrowly scoped, directly observed changes to a saved memory."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace

from .learning.maintenance import member_key
from .memory import (
    DISPUTED_TAG, MAX_LABELS, VERIFICATION_STRENGTH, Memory, MemoryInputError,
    _checked_body, _content_hash, _refuse_secrets, replacement_refusal,
)
from .store import RecordRow

MAX_EDITS = 8
MAX_PHRASE = 120
MAX_PHRASE_WORDS = 8
MAX_EVIDENCE = 600
_STATEMENT_BREAK = re.compile(r"[;\r\n]|[.!?](?:\s|$)")
_TOKEN = re.compile(r"\w+|[^\w\s]")
_LEFT_EDGE = r"(?<![\w-])(?<!\w[./:@])"
_RIGHT_EDGE = r"(?![\w-]|[./:@]\w)"


@dataclass(frozen=True)
class Edit:
    old: str
    new: str
    evidence: str


@dataclass(frozen=True)
class Correction:
    version: str
    edits: tuple[Edit, ...]


def correction_version(record: RecordRow) -> str:
    """An opaque write revision. Review receipts still use the semantic member key."""
    state = f"{member_key(record)}:{record.write_revision or ''}"
    return f"edit:{hashlib.sha256(state.encode('utf-8')).hexdigest()[:32]}"


def _phrase(text: str) -> re.Pattern[str]:
    return re.compile(f"{_LEFT_EDGE}{re.escape(text)}{_RIGHT_EDGE}")


def _subsequence(fewer: list[str], more: list[str]) -> bool:
    rest = iter(more)
    return len(fewer) < len(more) and all(token in rest for token in fewer)


def _patch(text: str, edits: tuple[Edit, ...]) -> str:
    if not 1 <= len(edits) <= MAX_EDITS:
        raise MemoryInputError(f"Provide between 1 and {MAX_EDITS} corrections.")
    spans: list[tuple[int, int, str]] = []
    for index, edit in enumerate(edits, 1):
        for phrase in (edit.old, edit.new):
            if (not phrase or phrase != phrase.strip() or len(phrase) > MAX_PHRASE
                    or len(phrase.split()) > MAX_PHRASE_WORDS or _STATEMENT_BREAK.search(phrase)
                    or not any(letter.isalnum() for letter in phrase)):
                raise MemoryInputError(
                    f"Edit {index} needs two short phrases from a single statement (at most {MAX_PHRASE_WORDS} "
                    "words each, without a full stop or semicolon). For a longer correction, use remember with "
                    "replaces, the whole corrected text, and wrong set to the exact words that are wrong.")
        if edit.old == edit.new:
            raise MemoryInputError(f"Edit {index} repeats the same phrase.")
        old, new = (_TOKEN.findall(phrase.casefold()) for phrase in (edit.old, edit.new))
        if _subsequence(old, new) or _subsequence(new, old):
            raise MemoryInputError(
                f"Edit {index} only adds or removes words or punctuation. This tool replaces a verified phrase. "
                "To remove a wrong claim, use remember with replaces and wrong; for an independent new fact use "
                "remember, distinct=true."
            )
        evidence = edit.evidence.strip()
        if (len(evidence) > MAX_EVIDENCE or evidence == edit.new
                or _phrase(edit.new).search(evidence) is None):
            raise MemoryInputError(f"Edit {index} needs what you directly saw, including the exact new phrase.")
        _refuse_secrets(evidence, (), ())
        anchor = _phrase(edit.old)
        match = anchor.search(text)
        if match is None or anchor.search(text, match.start() + 1) is not None:
            raise MemoryInputError(f"Edit {index} must match exactly once in the original memory.")
        spans.append((*match.span(), edit.new))
    parts: list[str] = []
    end = 0
    for start, stop, new in sorted(spans):
        if start < end:
            raise MemoryInputError("Corrections overlap. Give each changed phrase once.")
        parts.extend((text[end:start], new))
        end = stop
    return "".join([*parts, text[end:]])


def apply_checked(
    memory: Memory, record_id: str, correction: Correction, *,
    accepted: RecordRow | None = None, question_id: str | None = None,
) -> RecordRow:
    """Save a successor, or raise before saving. Settlement supplies the accepted record in its write transaction.

    Evidence is a direct observation reported by the agent, as with a checked settlement. The quote ties
    the report to the edit, while the caller remains responsible for checking the fact and its scope.
    """
    with memory.store.transaction():
        base = memory.store.get(record_id.strip().strip("[]"))
        if base is None or base.status != "active" or correction_version(base) != correction.version:
            raise MemoryInputError("That memory version is no longer active. Look it up again with recall.")
        held = memory.store.open_question_record_ids(except_id=question_id)
        if base.id in held:
            raise MemoryInputError("An open question involves this memory. Report what you saw with settle, or "
                                   "supply this conflict's task and accepted version to correct.")
        text = _patch(base.text, correction.edits)
        if _checked_body(text) != text:
            raise MemoryInputError("The correction needs to preserve the original formatting outside the edit.")
        _refuse_secrets(text, base.subjects, base.tags)
        if text == base.text:
            raise MemoryInputError("The corrections leave the memory as it was.")
        why = replacement_refusal(base, replace(base, text=text), verification="observed")
        if why or base.kind == "rule":
            detail = why or "rules require the user's own words"
            raise MemoryInputError(f"Cannot apply this correction: {detail}.")
        if accepted is not None:
            if (base.scope, base.project_id) != (accepted.scope, accepted.project_id):
                raise MemoryInputError("These memories belong to different scopes. The correction needs the same scope.")
            # A conflict identifies two whole records. It cannot establish that a sentence in one record
            # addresses every disagreement in the other. Requiring exact agreement leaves ambiguous pairs open.
            if text != accepted.text:
                raise MemoryInputError("The edits must produce the full accepted memory exactly. "
                                       "Both memories remain active and the conflict stays open.")
        return _save(memory, base, text, correction, accepted=accepted, held=held)


def _save(memory: Memory, base: RecordRow, text: str, correction: Correction, *,
          accepted: RecordRow | None, held: set[str]) -> RecordRow:
    store, now = memory.store, memory.now()
    content_hash = _content_hash(text, base.scope, base.project_id)
    duplicate = store.find_active_duplicate(content_hash, text=text)
    if duplicate is not None and (accepted is None or duplicate.id != accepted.id):
        raise MemoryInputError(f"The full corrected statement is already recorded at [{duplicate.id}]. "
                               "Use the existing replacement or settlement flow for identical memories.")
    evidence = [edit.evidence.strip() for edit in correction.edits]
    reason = "Checked correction: " + " | ".join(evidence)
    notes = store.notes_for([base.id, *([accepted.id] if accepted else [])])
    note = notes.get(base.id)
    new_phrases = {edit.old: edit.new for edit in correction.edits}
    subjects = tuple(dict.fromkeys(new_phrases.get(subject, subject) for subject in base.subjects))
    tags = tuple(tag for tag in base.tags if tag != DISPUTED_TAG)
    verification = "unverified" if base.verification == "unverified" else "observed"
    if accepted is not None:
        accepted_note = notes.get(accepted.id)
        merged_subjects = tuple(dict.fromkeys((*subjects, *accepted.subjects)))
        merged_tags = tuple(dict.fromkeys((*tags, *(tag for tag in accepted.tags if tag != DISPUTED_TAG))))
        different_filing = (note is not None and accepted_note is not None
                            and (note["system_id"], note["facet"]) != (accepted_note["system_id"], accepted_note["facet"]))
        # A scoped settlement can only produce the accepted body. Keeping the accepted row beside that
        # successor would create a duplicate, so first make sure the two records can share one successor.
        if (accepted.id in held or accepted.kind != base.kind or different_filing
                or max(len(merged_subjects), len(merged_tags)) > MAX_LABELS
                or VERIFICATION_STRENGTH[accepted.verification] > VERIFICATION_STRENGTH[verification]
                or replacement_refusal(accepted, replace(base, text=text, verification=verification)) is not None):
            raise MemoryInputError("The accepted memory needs to remain separate. Both memories remain active "
                                   "and the conflict stays open.")
        subjects, tags = merged_subjects, merged_tags
        note = note or accepted_note
    record_id = memory._new_id()
    store.insert_record(
        record_id=record_id, kind=base.kind, text=text, subjects=subjects, tags=tags,
        scope=base.scope, project_id=base.project_id,
        # The observation covers the edits. The record-wide label is no stronger than either part, and the
        # dates must not make any retained claim look newer. The old record retains its original provenance.
        verification=verification,
        source_kind="agent", source_agent=memory.agent, content_hash=content_hash, now=now,
        created_at=base.created_at, confirmed_at=base.confirmed_at, undated=base.confirmed_at is None,
    )
    if note is not None:
        alternatives = "|".join(map(re.escape, sorted(new_phrases, key=len, reverse=True)))
        old_phrases = f"{_LEFT_EDGE}(?:{alternatives}){_RIGHT_EDGE}"
        headline = re.sub(old_phrases, lambda match: new_phrases[match[0]], note["headline"])
        store.set_note(record_id, headline=headline, system_id=note["system_id"], facet=note["facet"],
                       written_by=note["written_by"], now=now)
    store.supersede(base.id, record_id, now=now, reason=reason)
    if accepted is not None:
        store.supersede(accepted.id, record_id, now=now, reason=reason)
    record = store.get(record_id)
    assert record is not None
    memory.record_event("remember", text, outcome="corrected", project_id=base.project_id,
                        record_ids=[record_id, base.id], details={"evidence": evidence})
    return record
