"""Apply directly observed changes to the passages of a saved memory that are wrong, and leave the rest alone.

The agent names each wrong passage and what takes its place, and the code writes the memory: nothing else in it can be
lost, whatever the passages' length. Up to 2026-12-26 a passage could have eight words and no full stop, and what was seen had to repeat
the new words: 25 of 32 corrections of agents were refused for that, while ``remember`` with ``replaces`` and ``wrong`` took
the same change (docs/research/2026-12-26-refusals)."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, replace

from .learning.maintenance import _polarity, added_not_reaches, lost_words, member_key, turns_around
from .memory import (
    DISPUTED_TAG, MAX_LABELS, VERIFICATION_STRENGTH, Memory, MemoryInputError,
    _checked_body, _content_hash, _refuse_secrets, replacement_refusal, significant_words,
)
from .store import RecordRow

MAX_EDITS = 8
MAX_PHRASE = 1000
MAX_EVIDENCE = 1000
MAX_HEADLINE_WORDS = 80   # characters of new words that may go into a headline; with more it is written anew
_DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b")
_VALUE = re.compile(r"[^\s,;()\[\]{}\"'`]*\d[^\s,;()\[\]{}\"'`]*")
_TOKEN = re.compile(r"\w+|[^\w\s]")
_JOINS = "./:@\\-_"
_LEFT_EDGE = r"(?<![\w-])(?<!\w[./:@])"
_RIGHT_EDGE = r"(?![\w-]|[./:@]\w)"


@dataclass(frozen=True)
class Edit:
    old: str
    new: str
    evidence: str


@dataclass(frozen=True)
class Correction:
    version: str | None   # none: the wrong words, which must still stand in the active memory, say which one it is
    edits: tuple[Edit, ...]


def correction_version(record: RecordRow) -> str:
    """An opaque write revision. Review receipts still use the semantic member key."""
    state = f"{member_key(record)}:{record.write_revision or ''}"
    return f"edit:{hashlib.sha256(state.encode('utf-8')).hexdigest()[:32]}"


def _phrase(text: str) -> re.Pattern[str]:
    # "/srv/data" is not in "/mnt/srv/data", nor "/srv/" in "/srv/data": a passage names whole words and paths. Only
    # one of several words may end within a path ("reads it with -i /home/me/").
    left = _LEFT_EDGE if text[:1].isalnum() or text[:1] in _JOINS else ""
    right = _RIGHT_EDGE if text[-1:].isalnum() else r"(?!\w)" if text[-1:] in _JOINS and " " not in text else ""
    return re.compile(left + r"\s+".join(re.escape(word) for word in text.split()) + right)


def _unseen(old: str, new: str, evidence: str) -> list[str]:
    """What ``new`` says beyond ``old`` that ``evidence`` (what the agent saw) does not show: every value (a name or
    number with a digit in it), and the other words when none of them is there. A date is left out where ``old`` has
    none: it says when the agent looked.

    It cannot show that the agent saw it. It catches a correction that says something else than its own evidence."""

    def shown(value: str, there: str) -> bool:   # as a whole: 80 is not in 8080, nor 1.2 in 1.2.3
        there = there if _DATE.search(value) or re.fullmatch(r"20\d\d", value) else _DATE.sub(" ", there)
        return re.search(rf"(?<![^\W_])(?<!\d\.){re.escape(value)}(?![^\W_]|\.\d)", there) is not None

    before, seen = old.casefold(), evidence.casefold()
    said = new if _DATE.search(old) else _DATE.sub(" ", new)
    values = [value for found in _VALUE.findall(said.casefold())
              if (value := found.strip(".:!?*_")) and not shown(value, before)]
    missing = [value for value in values if not shown(value, seen)]
    _, added = lost_words(new, old)
    _, lost = lost_words(" ".join(added), evidence)
    if added and lost == added and len(missing) == len(values):
        missing += sorted(lost)
    return list(dict.fromkeys(missing))


def _denies_the_rest(text: str, spans: list[tuple[int, int, Edit]]) -> bool:
    """Whether a "not" the edits bring in may turn around words of the memory around them, which no edit names."""

    parts: list[tuple[str, str | None]] = []   # the corrected memory, and for a passage of it the words it replaces
    end = 0
    for start, stop, edit in sorted(spans, key=lambda span: span[:2]):
        parts += [(text[end:start], None), (edit.new, edit.old)]
        end = stop
    return added_not_reaches([*parts, (text[end:], None)])


def _subsequence(fewer: list[str], more: list[str]) -> bool:
    rest = iter(more)
    return len(fewer) < len(more) and all(token in rest for token in fewer)


def _patch(text: str, edits: tuple[Edit, ...]) -> str:
    if not 1 <= len(edits) <= MAX_EDITS:
        raise MemoryInputError(f"Provide between 1 and {MAX_EDITS} corrections.")
    spans: list[tuple[int, int, Edit]] = []
    seen = " ".join(edit.evidence for edit in edits)
    for index, edit in enumerate(edits, 1):
        for phrase in (edit.old, edit.new):
            if (not phrase or phrase != phrase.strip() or len(phrase) > MAX_PHRASE
                    or not any(letter.isalnum() for letter in phrase)):
                raise MemoryInputError(
                    f"Edit {index} needs the exact wrong passage of the memory (old) and what takes its place (new), "
                    f"at most {MAX_PHRASE} characters each. Give passages that are far apart as separate edits.")
        if edit.old == edit.new:
            raise MemoryInputError(f"Edit {index} repeats the same phrase.")
        old, new = (_TOKEN.findall(phrase.casefold()) for phrase in (edit.old, edit.new))
        adds_a_word = any(any(letter.isalnum() for letter in token) for token in (Counter(new) - Counter(old)))
        takes_a_word = any(any(letter.isalnum() for letter in token) for token in (Counter(old) - Counter(new)))
        if (_subsequence(old, new) and (not adds_a_word or turns_around(edit.old, edit.new))
                or _subsequence(new, old) and (not takes_a_word or turns_around(edit.new, edit.old))):
            raise MemoryInputError(
                f"Edit {index} only adds or removes punctuation or a \"not\". To turn a wrong claim around, give the "
                "whole claim as old and what holds instead as new, in its own words, or use remember with replaces, "
                "the whole corrected text, and wrong set to the exact wrong words."
            )
        evidence = edit.evidence.strip()
        if len(evidence) > MAX_EVIDENCE or not evidence or evidence.strip(".") == edit.new.strip("."):
            raise MemoryInputError(f"Edit {index} needs evidence: where you looked and what you directly saw there "
                                   f"(at most {MAX_EVIDENCE} characters), not only the new words again.")
        if unseen := _unseen(edit.old, edit.new, seen):
            raise MemoryInputError(f"Edit {index}: what you saw does not show {', '.join(unseen[:8])}. Put in evidence "
                                   "where you saw it, or leave it out of the new words.")
        _refuse_secrets(evidence, (), ())
        anchor = _phrase(edit.old)
        match = anchor.search(text)
        if match is None or anchor.search(text, match.start() + 1) is not None:
            raise MemoryInputError(f"Edit {index} must match exactly once in the original memory: copy old from its "
                                   "text, with enough words around it to be the only such place.")
        spans.append((*match.span(), edit))
    parts: list[str] = []
    end = 0
    for start, stop, edit in sorted(spans, key=lambda span: span[:2]):
        if start < end:
            raise MemoryInputError("Corrections overlap. Give each changed phrase once.")
        parts.extend((text[end:start], edit.new))
        end = stop
    if _denies_the_rest(text, spans):
        raise MemoryInputError("The \"not\" in the new words may also turn around the words beside the passage, which stay. "
                               "Give the whole sentence it stands in as old, and the whole corrected sentence as new.")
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
        if (base is None or base.status != "active"
                or correction.version is not None and correction_version(base) != correction.version
                or correction.version is None and (accepted is not None or question_id is not None)):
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


def _speaks_of_the_change(headline: str, edits: tuple[Edit, ...]) -> bool:
    """Whether a memory's headline may say what the edits took out, and not in words that can be replaced in it."""

    for edit in edits:
        if _phrase(edit.old).search(headline):
            if len(edit.new) > MAX_HEADLINE_WORDS:
                return True
            continue
        shared = significant_words(headline) & significant_words(edit.old)
        if shared - significant_words(edit.new):
            return True
        if shared and _polarity(headline) and _polarity(edit.old) != _polarity(edit.new):
            return True
    return False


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
    if note is not None and accepted is None and _speaks_of_the_change(note["headline"], correction.edits):
        note = None   # filed and headed anew, as any other replacement is
    if note is not None:
        flat = {" ".join(old.split()): " ".join(new.split()) for old, new in new_phrases.items()}
        old_phrases = "|".join(_phrase(old).pattern for old in sorted(flat, key=len, reverse=True))
        headline = re.sub(old_phrases, lambda match: flat[" ".join(match[0].split())], note["headline"])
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
