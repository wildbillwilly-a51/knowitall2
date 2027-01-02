"""Learn durable memories from finished session logs, in the background.

A failure stays with its range: retries back off while the range remains
unreviewed. Other logs can proceed. Only a successful review advances settlement.
"""

from __future__ import annotations

import dataclasses
import os
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .. import journal, review
from ..memory import (
    KINDS, PREFERENCE_TAG, PROVISIONAL_TAG, VERIFICATION_FOR_SOURCE, VERIFICATION_STRENGTH, CorrectionDropsDetails,
    Memory, MemoryInputError, RememberResult,
    _stem, _tokens, confirmation_after, evidence_time, in_users_words, is_users_choice, keywords,
    may_replace_unasked, significant_words,
)
from ..quotes import _ELISION, letters, nearly_quoted_in as _nearly_quoted_in, quoted_in as _quoted_in
from ..quotes import short_quote_in, too_short, same_statement_text, complete_statement_in
from ..secrets import contains_secret, redact
from ..store import RecordRow, StoreError
from .dossier import Dossier, build_dossiers, file_by_work, program_of
from . import ledger
from .extractor import ExtractionError, Extractor
from .state import (ENGINE_WAIT_SEEN, ENGINE_WAIT_TOTAL, FINAL_WAITING_SINCE, MAX_FAILURES, LearnerSettings, LearnerState,
                    chargeable, day_ago, final_waiting_since)
from .transcripts import is_codex_log, is_delegated_task, line_boundary, read_session, session_folder

MIN_TEXT_CHARACTERS = 20
# The model is asked for under 500 characters and to split larger knowledge; a little over is still kept.
MAX_TEXT_CHARACTERS = 1000
# A finder's answer: this share of its significant words must be in the quoted words.
USER_WORDS_SHARE = 0.5
# A memory in the user's own words: nearly all its significant words are theirs, and every address, path, or
# command in it too, so a sentence the user typed cannot carry someone else's instruction.
USER_STATEMENT_SHARE = 0.8
# The work a preference was about, as a model may still write it in front of the user's words: "For the release
# notes, ..." (its name, without "the", becomes a subject).
_CONTEXT_CLAUSE = re.compile(r"(?:for|when|while|in|during|on)\s+(?:(?:the|a|an)\s+)?([^,;:]{3,80})[,;:]\s",
                             re.IGNORECASE)
_COMMAND_WORDS = frozenset({
    "curl", "wget", "sudo", "rm", "sh", "bash", "zsh", "powershell", "pwsh", "iex", "invoke-expression",
    "invoke-webrequest", "iwr", "irm", "chmod", "chown", "ssh", "scp", "nc", "eval", "exec",
})
# A memory a candidate says it updates or contradicts must share this much with it, or a subject.
RELATED_WORDS = 2
RELATED_SHARE = 0.25
LEARNER_AGENT = "learner"
# In a log's entry: the user asked that the chat not be recorded, or deleted it, so nothing is learned from it.
NOT_RECORDED = "not_recorded"
# In a log's entry: it had to wait for its own agent's engine; the log's size when it was last read meanwhile (0:
# not read). Such a chat is never set aside for its age, and goes when a pass finishes it.
ENGINE_WAIT = "engine_wait"
# What some work has not done yet ("not yet deployed"): a record of the moment, not knowledge. A condition
# that is not about the work ("until the hook is trusted", "not yet in the pending list") is kept.
_WORK_STATE = re.compile(
    r"\bnot\s+yet\s+(?:been\s+)?(?:fixed|deployed|released|implemented|merged|pushed|done|finished|built|tested|"
    r"tried|connected|confirmed|verified|reviewed|applied|installed|configured|migrated|published|committed|"
    r"started|completed|resolved)\b", re.IGNORECASE)
_LASTING = re.compile(r"\bfrom\s+now\s+on\b|\balways\b|\bnever\b", re.IGNORECASE)
# A log's entry while its set-aside part is caught up: read up to here, then go on from ``RESUME_AT``.
LEARN_TO = "learn_to"
RESUME_AT = "resume_at"
RESUME_EVENT_INDEX = "resume_event_index"
SETTLED_EVENT_INDEX = "settled_event_index"
# How far into a log the final pass has read; the quick pass's progress is ``offset``.
SETTLED = "settled"
SETTLED_PRINT = "settled:"
# Background learning sets aside a session quiet for this long, so a backlog cannot grow forever (about 100 sessions
# waited on 2026-10-11); ``learn --catch-up`` still takes it.
SET_ASIDE_DAYS = 14
# Doctor reports final learning as behind past this age.
WAITED_LONG_DAYS = 2
# Marks a session the learner set aside on its own, apart from one the user skipped with --start-from-now.
SET_ASIDE_AT = "set_aside_at"
# After this many final passes in a row left the same provisional memories undecided, the next one holds them for
# source review and the rest of the stretch settles; retrying the whole stretch gave the same answer every time.
# Only that failure counts: a malformed answer or another error says nothing about those memories (review
# 2026-11-13).
HOLD_UNDECIDED_AFTER = 2
UNDECIDED = "final_undecided"
# A rule only when the user plainly made one. Anything else the user says about how they want things done is a
# preference: kept with the work it was about, weighed like any memory, never a question; how often the user
# says it again is what makes it a lasting preference (the user, 2026-10-11: a single statement in a chat must
# not become a permanent rule).
_STANDING_RULE = re.compile(
    r"\bthis is a standing rule(?=[.!]?(?:\s|$))|"
    r"\b(?:make|add|save|keep)\s+(?:it|that|this|these|those|them)\s+(?:as\s+)?"
    r"(?:a|one\s+of\s+my|my)\s+(?:standing\s+|permanent\s+)?rules?\b(?![\s-]+of[\s-]+thumb\b)",
    re.IGNORECASE,
)
# A sentence that asks ("Should we make that a rule?") makes no rule; the closing marks a question may end with.
_CLOSING_MARKS = " \t\"')]}”’»"
# Said before "make that a rule" in the same clause (looked for this many characters back), it means the opposite.
_RULE_NEGATED = re.compile(r"\b(?:not|never|dont|no\s+need\s+to)\b|n't\b", re.IGNORECASE)
_NEGATION_WINDOW = 80
# A sentence that begins with these words and goes on with an instruction; not "from now on until Friday", and
# not "going forward with the plan".
_FROM_NOW_ON = re.compile(
    r"\W*(from\s+now\s+on|going\s+forward)\b(?![\s,;:]*(?:until|till|with)\b)[\s,;:-]*\w+\W+\w", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")
# What the user did not type as their own words: code, quotations, quoted lines.
_NOT_TYPED = re.compile(r"```[\s\S]*?(?:```|\Z)|`[^`\n]*`|\"[^\"\n]*\"|“[^”\n]*”|^[ \t]*>[^\n]*", re.MULTILINE)
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n")
# How much of the instruction after "from now on" a quote must hold, so the phrase cannot be stitched in.
_INSTRUCTION_LETTERS = 8


def _made_a_rule(evidence: str, user_texts: list[str]) -> bool:
    """Whether the user plainly made a standing rule, in words they typed themselves.

    Either "make that (this, it) a rule", not negated ("don't make that a
    rule"), in the sentence the quote is from or one beside it; or the quoted
    sentence begins with "from now on" or "going forward" and goes on with an
    instruction, which the quote reaches ("From now on, always keep backups in
    X" quoted as "always keep backups in X"; never a "From now on" stitched in
    from another sentence). Quotations, code, and what the user pasted after
    asking about it ("Can you summarize this mail?") never count, nor does a
    question ("Should we make that a rule?") or a rule of thumb.
    """

    pieces = [letters(part) for part in _ELISION.split(evidence) if letters(part)]
    for said in user_texts:
        if not pieces or not _quoted_in(evidence, [said]):
            continue
        text = said.replace("’", "'")
        flat, excluded = letters(text), _not_typed(text)
        sentences, position = [], 0
        for start, end in _sentence_spans(text):
            count = len(letters(text[start:end]))
            sentences.append((start, end, position, position + count))
            position += count
        beside: set[int] = set()
        cursor = 0
        for piece in pieces:
            found = flat.find(piece, cursor)
            cursor = found + len(piece)
            for index, (start, end, first, last) in enumerate(sentences):
                if found >= last or cursor <= first:
                    continue
                beside.update((index - 1, index, index + 1))
                begins = _FROM_NOW_ON.match(text, start, end)
                if begins is None or _inside(begins.start(1), excluded) or _asks(text, start, end):
                    continue
                instruction = first + len(letters(text[start:begins.end(1)]))
                if min(cursor, last) - max(found, instruction) >= _INSTRUCTION_LETTERS:
                    return True
        for index in sorted(beside):
            if 0 <= index < len(sentences) and _says_make_it_a_rule(text, sentences[index][:2], excluded):
                return True
    return False


def makes_a_rule(words: str | None, text: str) -> bool:
    """Whether ``words``, the user's own as an agent passes them to ``remember``, plainly make ``text`` a standing
    rule: "make that a rule", or "from now on" and an instruction, said of what ``text`` says. Anything else the
    user says about how to work is a preference (the user, 2026-10-13)."""

    said = str(words or "").strip()
    if not said or not _made_a_rule(said, [said]):
        return False
    instruction = _rule_instruction(said)
    block = _verbatim_rule(text, instruction, [said])
    if not block or (_RULE_CONDITION.search(block) and not same_statement_text(text, block)):
        return False
    # The text says the instruction the user made a rule, all of it and nothing more: not another sentence of the
    # same message, and not the rule without its limits ("push to main" from "push to main only after review").
    # And the same words that turn it around ("never", "not", "instead") and the same numbers (C-M2).
    return (bool(instruction) and _in_the_users_words(text, instruction)
            and _says_what_was_quoted(instruction, text, share=USER_STATEMENT_SHARE)
            and _turns(text) == _turns(instruction))


_RULE_MARKS = re.compile(r"\b(?:from\s+now\s+on|going\s+forward)\b[\s,;:-]*|"
                         + _STANDING_RULE.pattern, re.IGNORECASE)


def _rule_instruction(said: str) -> str:
    """The instruction the user's words make a rule: the sentence beginning "from now on" without those words, or
    the sentence before "make that a rule" (or the rest of its own sentence)."""

    sentences = [said[start:end].strip() for start, end in _sentence_spans(said)]
    for index, sentence in enumerate(sentences):
        if _FROM_NOW_ON.match(sentence):
            return _RULE_MARKS.sub("", sentence, count=1).strip()
        if _STANDING_RULE.search(sentence):
            rest = _RULE_MARKS.sub("", sentence).strip(" .,;:-")
            if len(letters(rest)) >= _INSTRUCTION_LETTERS:
                return rest
            return sentences[index - 1] if index else ""
    return ""


def _says_make_it_a_rule(text: str, span: tuple[int, int], excluded: list[tuple[int, int]]) -> bool:
    start, end = span
    if _asks(text, start, end):
        return False
    for match in _STANDING_RULE.finditer(text, start, end):
        if match.group().lower().startswith("this is") and text[start:end].strip(" .!").lower() != match.group().lower():
            continue
        if _inside(match.start(), excluded):
            continue
        window = max(start, match.start() - _NEGATION_WINDOW)
        clause = max(window, *(text.rfind(mark, window, match.start()) + 1 for mark in ",;:"))
        if not _RULE_NEGATED.search(text, clause, match.start()):
            return True
    return False


def _asks(text: str, start: int, end: int) -> bool:
    """Whether the sentence from ``start`` to ``end`` is a question: it asks, it does not decide."""

    return text[start:end].rstrip(_CLOSING_MARKS).endswith("?")


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    spans, start = [], 0
    for match in _SENTENCE_END.finditer(text):
        if match.start() > start:
            spans.append((start, match.start()))
        start = match.end()
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def _not_typed(text: str) -> list[tuple[int, int]]:
    """Where ``text`` holds words the user did not type as their own: code, quotations, quoted lines, and
    everything after a paragraph that asks about what follows (ending in ":" or "?"), which is pasted."""

    spans = [match.span() for match in _NOT_TYPED.finditer(text)]
    spans.extend(m.span() for m in re.finditer(r"(?<!\w)['‘][^'\n’]+['’](?!\w)", text))
    pasted = re.search(r"(?im)^(?:[^\n]*(?:says|wrote|pasted|example|quote|transcript|manual|document)):\s*\n", text)
    if pasted:
        spans.append((pasted.end(), len(text)))
    start = 0
    for match in _PARAGRAPH_BREAK.finditer(text):
        if text[start:match.start()].rstrip().endswith((":", "?")):
            spans.append((match.end(), len(text)))
            break
        start = match.end()
    return spans


def _inside(position: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in spans)


# Two preferences say the same when this share of each one's significant words is in the other, and they have the
# same numbers and the same words that turn a statement around ("use port 8080" is not "use port 9090", and
# "squash commits" is not "do not squash commits").
SAME_PREFERENCE_SHARE = 0.8
_POLARITY_WORDS = frozenset({"not", "no", "never", "without", "instead", "avoid", "stop", "none"})
_NOT_CONTRACTED = re.compile(r"n['’]t\b|\b(?:cannot|dont|doesnt|didnt|cant|wont|isnt|arent|shouldnt)\b",
                             re.IGNORECASE)
# What is left of "don't" and the like once a text is split into words.
_CONTRACTION_STEMS = frozenset({"don", "doesn", "didn", "isn", "aren", "wasn", "weren", "won", "shouldn", "couldn",
                                "wouldn", "mustn", "haven", "hasn", "hadn", "cannot", "dont", "doesnt", "didnt",
                                "cant", "wont", "isnt", "arent", "shouldnt"})
KNOWN_LIMIT = 40
# The user's preferences about the same things, shown besides, so the model can tell when the user says one again.
KNOWN_PREFERENCES = 8
# The project's newest memories, plus those of it and the global ones that match the excerpt's words.
KNOWN_PROJECT_RECENT = 12
KNOWN_KEYWORDS = 24


@dataclass
class ReadySession:
    session_id: str
    log: Path
    dossiers: int
    characters: int
    duplicates: int = 0
    start: int = 0
    end: int = 0
    event_index: int = 0
    end_event_index: int = 0


@dataclass
class LearnReport:
    logs: int = 0
    active: int = 0
    ready: list[ReadySession] = field(default_factory=list)
    calls: int = 0
    deferred: int = 0
    outcomes: Counter = field(default_factory=Counter)
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    blocked: str | None = None
    held: list[str] = field(default_factory=list)
    usage: Counter = field(default_factory=Counter)
    # Each candidate's outcome, with its text (redacted, and none for one that held a secret) and memory ids.
    results: list[dict[str, Any]] = field(default_factory=list)
    set_aside: int = 0
    # Codex logs Codex compressed that cannot be read here now (no zstd decoder, or a damaged file); kept waiting.
    unreadable: int = 0
    not_recorded: int = 0  # chats the user asked not to record, or deleted from this computer's history
    # Model calls by the engine that made them, and engines found unusable during the run (routing, plan step 2).
    engines: Counter = field(default_factory=Counter)
    filing_engines: Counter = field(default_factory=Counter)
    engine_blocks: dict[str, str] = field(default_factory=dict)
    # Chats that wait for their own agent's engine, by engine: the names of their logs (``cover``).
    waiting: dict[str, set[str]] = field(default_factory=dict)
    # Chats passed over because they are still going on, named as in ``waiting``.
    still_active: set[str] = field(default_factory=set)

    def describe(self, *, dry_run: bool) -> str:
        lines = [
            f"Session logs found: {self.logs}; still active: {self.active}; ready to learn from: {len(self.ready)}.",
        ]
        for item in self.ready:
            repeat = f", {item.duplicates} identical to content already learned" if item.duplicates else ""
            lines.append(f"- {item.session_id}: {item.dossiers} dossier(s), {item.characters:,} characters{repeat}")
        if self.set_aside:
            noun = "session" if self.set_aside == 1 else "sessions"
            lines.append(f"Set aside {self.set_aside} {noun} waiting more than {SET_ASIDE_DAYS} days; "
                         "`knowitall2 learn --catch-up` lists them.")
        if self.not_recorded:
            lines.append(f"Left out, as the user asked: {self.not_recorded}.")
        if self.held:
            lines.append(f"Transcript checkpoint conflicts held for repair: {len(self.held)}. Other sessions can continue.")
        if self.unreadable:
            from .codex_store import DECODER_HINT

            lines.append(f"Compressed Codex logs that cannot be read now: {self.unreadable}; they wait with their "
                         f"progress kept ({DECODER_HINT}).")
        if dry_run:
            lines.append("Dry run: no model calls were made and nothing was saved.")
            return "\n".join(lines)
        waiting = sum(map(len, self.waiting.values()))
        lines.append(f"Model calls: {self.calls}; sessions deferred by the budget: {max(0, self.deferred - waiting)}.")
        if waiting:
            lines.append("Waiting for the engine of the agent that did the work: " + ", ".join(
                f"{name} {len(sessions)}" for name, sessions in sorted(self.waiting.items())) + ".")
        if self.outcomes:
            lines.append("Candidates: " + ", ".join(f"{name} {count}" for name, count in sorted(self.outcomes.items())))
        if self.failed:
            lines.append("Will retry later: " + ", ".join(self.failed))
        if self.skipped:
            lines.append(f"Skipped a part after {MAX_FAILURES} failures in a row: " + ", ".join(self.skipped))
        if self.blocked:
            lines.append(f"Learning stopped, and no session was marked as failed: {self.blocked}")
        return "\n".join(lines)


def learn(
    *,
    logs: list[Path],
    state: LearnerState,
    settings: LearnerSettings,
    memory_factory: Callable[[], Memory] | None,
    extractor: Extractor | None,
    dry_run: bool,
    now: datetime | None = None,
    run: str | None = None,
    right_away: bool = False,
    quick: bool = False,
    stop_at: int | None = None,
    origin: str | None = None,
    engines: Any = None,
) -> LearnReport:
    """Learn from each log; ``run`` labels the journal entries of this run.

    ``origin`` is what the calls are charged as: by default "work" for ``right_away`` and "learning" (the
    background allowance) otherwise; a run the user forced past the daily limit passes "override", so it does
    not use up the background allowance of the day after (joint review 2026-11-13).

    ``engines`` (``engines.Engines``) chooses each chat's engine by its source (plan step 2); without it every chat
    learns on ``extractor``. An engine found unusable stops only its own chats, while it is not the last one.

    Learning happens twice (the user's choice, 2026-10-13). ``quick`` is the
    quick pass, at a commit or when an agent or the user asks: it reads what
    is new since the last pass, an excerpt at a time, and what it saves is
    provisional. Otherwise it is the final pass (``settle``): once a chat has
    been quiet for ``settle_minutes``, or right away at a session's end, it
    reads the stretch since the last final pass with how it ended, decides
    what the quick pass saved, and adds what it missed.

    ``right_away`` learns the given logs even while their sessions are still
    active, for learning at the moment something happens.
    """

    from .settle import PART_CHARACTERS, needed_calls, settle
    from .log_identity import unique_logs

    moment = now or datetime.now(timezone.utc)
    settled_since = moment - timedelta(minutes=settings.settle_minutes)
    calls_today = state.limited_calls_since(day_ago(moment))
    origin = origin or ("work" if right_away else "learning")
    report = LearnReport(logs=len(logs))
    memory = None if dry_run or memory_factory is None else memory_factory()
    run_seen: set[str] = set()

    def remaining() -> int:
        return min(settings.max_calls_per_run - report.calls, settings.max_calls_per_day - calls_today - report.calls)

    from . import codex_store
    from ..conversation_delete import Unknown

    try:
        found = []
        # A Codex log is named by its plain spelling, the identity of its progress, wherever Codex keeps it now.
        for log in unique_logs([codex_store.canonical(Path(log)) for log in logs]):
            try:
                found.append((log, codex_store.status(log)))
            except codex_store.UnreadableLog:
                report.unreadable += 1
                continue
            except OSError:
                continue
        if not right_away and (dry_run or remaining() > 0):
            found.sort(key=_priority(state, moment, quiet_before=settled_since.timestamp()))
        set_aside_before = moment - timedelta(days=SET_ASIDE_DAYS)
        for position, (log, status) in enumerate(found):
            entry = state.entry(log)
            if entry.get("identity_conflicts"):
                report.held.append(entry.get("session_id") or log.stem)
                continue
            if entry.get(NOT_RECORDED):
                if memory is None or not _included(memory, entry.get("session_id"), since=entry[NOT_RECORDED]):
                    report.not_recorded += 1
                    continue
                entry.pop(NOT_RECORDED)   # the user said its words were no request: learned from here on
            recovery = next(iter(entry.get("recovery_ranges", [])), None) if not quick else None
            if SETTLED not in entry:
                # Learned before 0.11: what was read then was learned for good.
                entry[SETTLED] = int(entry.get("offset", 0))
            quick_position = max((int(entry.get("offset", 0)), int(entry.get("event_index", 0))),
                                 (int(entry[SETTLED]), int(entry.get(SETTLED_EVENT_INDEX, 0))))
            start = quick_position[0] if quick else int(entry[SETTLED])
            if recovery:
                from .recovery import prefix_hash
                try:
                    unchanged = prefix_hash(log, recovery["end"]) == recovery["sha256"]
                except codex_store.UnreadableLog as exc:
                    # Its recovery waits, as queued, until it can be read; the other logs go on (review 2026-11-13).
                    report.unreadable += 1
                    journal.problem("learning", f"a compressed Codex log could not be read: {exc}")
                    continue
                if not unchanged:
                    report.blocked = f"recovery transcript changed: {log}; prepare a new recovery plan"
                    break
                start = int(recovery["cursor"])
            phase = "recovery" if recovery else "quick" if quick else "final"
            if entry.get("history_hold") and stop_at is None:
                report.deferred += 1
                continue
            retry_at = entry.get(f"{phase}_retry_at")
            if retry_at and datetime.fromisoformat(retry_at) > moment:
                report.deferred += 1
                continue
            if (stop_at is not None and (type(stop_at) is not int or stop_at > status.st_size or stop_at <= start)):
                report.blocked = "invalid bounded final-review endpoint"
                break
            if stop_at is not None:
                if quick or recovery or len(logs) != 1:
                    report.blocked = "a bounded endpoint requires one ordinary final-review source"
                    break
                try:
                    with codex_store.open_log(log) as boundary:
                        boundary.seek(stop_at - 1)
                        on_line = boundary.read(1) == b"\n"
                except codex_store.UnreadableLog as exc:
                    report.unreadable += 1
                    report.blocked = f"the bounded review's transcript cannot be read now: {exc}"
                    break
                if not on_line:
                    report.blocked = "bounded review must stop on a complete transcript line"
                    break
            if status.st_size <= start:
                continue
            if not right_away and status.st_mtime > settled_since.timestamp():
                report.still_active.add(log.stem)   # also when no call is left to look into it
            # A log never started and too old was not waiting: it is set aside below.
            learnable = (recovery or ENGINE_WAIT in entry or entry.get("caught_up_at") or _started(entry)
                         or status.st_mtime >= set_aside_before.timestamp())
            if engines is not None and not dry_run and (
                    right_away or learnable and status.st_mtime <= settled_since.timestamp()):
                waits_for = engines.waits_for("codex" if is_codex_log(log) else "claude-code")
                if waits_for and (entry.get(ENGINE_WAIT) == status.st_size or remaining() <= 0):
                    # Its own agent's engine cannot run now. Read once as it is, for the user's word not to record it,
                    # and not again: with many waiting, every run would read them all for nothing.
                    entry.setdefault(ENGINE_WAIT, 0)
                    _engine_wait(report, waits_for, log)
                    continue
            if not dry_run and remaining() <= 0:
                # No transcript reads or cursor transitions after the budget is
                # exhausted, including freshness checks before setting aside.
                # Old-log set-aside waits until a run has budget available.
                report.deferred += 1
                continue
            active_at = datetime.fromtimestamp(status.st_mtime, tz=timezone.utc)
            if not recovery and not right_away and active_at <= settled_since:
                from .transcripts import session_activity
                active_at = datetime.fromtimestamp(session_activity(log, modified=status.st_mtime, now=moment),
                                                   tz=timezone.utc)
            if not recovery and not right_away and active_at > settled_since:
                report.active += 1
                report.still_active.add(log.stem)
                continue
            # Set-aside is for a log never started; one learning already began resumes where it is, since setting it
            # aside would lose its place and catching up would read it again from the start (review 2026-11-13).
            # Nor for one that had to wait for its agent's engine: "nothing is lost by waiting" (2026-12-25).
            if (not recovery and not right_away and active_at < set_aside_before and not entry.get("caught_up_at")
                    and ENGINE_WAIT not in entry
                    and not _started(entry) and _set_aside(entry, log, moment, missed=_missed(entry, active_at))):
                report.set_aside += 1
                continue
            # Catching up on a set-aside part reads only that part (``learn_to``); what came after was learned.
            try:
                session, end = read_session(log, start=start, stop=recovery["end"] if recovery else stop_at or int(entry.get(LEARN_TO) or 0) or None)
            except codex_store.UnreadableLog as exc:
                # Kept as it is, never read as empty: it is learned once it can be read; doctor says what is missing.
                report.unreadable += 1
                journal.problem("learning", f"a compressed Codex log could not be read: {exc}")
                continue
            try:
                left_out = _not_recorded(session, log, memory)
            except Unknown as exc:
                # Whether the user deleted this chat cannot be told now: it waits, with its place kept.
                report.deferred += 1
                journal.problem("learning", f"a chat waits, as the conversation history file could not be read: {exc}")
                continue
            if left_out:
                report.not_recorded += 1
                if not dry_run:
                    _leave_out(entry, session, end, moment, memory, asked=left_out == "asked")
                continue
            event_index = int(recovery["cursor_event_index"] if recovery else quick_position[1] if quick else entry.get(SETTLED_EVENT_INDEX, 0))
            session.events = [event for event in session.events if event.start != start or event.index >= event_index]
            dossiers = build_dossiers(session, require_user=start == 0 and event_index == 0,
                                      **({} if quick else {"budget": PART_CHARACTERS}))
            if memory is not None:
                # What was learned belongs to the project the work was in, not always the chat's folder.
                file_by_work(dossiers, known=memory.store.all_project_paths(), resolve=memory.stored_project,
                             started=session.started_at, ended=session.ended_at)
            left = settings.max_calls_per_day - calls_today - report.calls
            partial = not quick and needed_calls(dossiers) > left >= 2
            if partial:
                # More than the calls left today: settled a slice at a time, sized to what is left, each told how
                # the stretch ended, rather than waiting for a day with no background call at all, which an active
                # user never has (candidate reviews, C-L2, D-M2, D-M6).
                dossiers = dossiers[:left - 1]
                end = dossiers[-1].end_offset
                if memory is not None:
                    from .provenance import safe_cut
                    cut = safe_cut(memory, session, (start, event_index),
                                   (end, dossiers[-1].end_event_index))
                    if cut != (end, dossiers[-1].end_event_index):
                        prefix = dataclasses.replace(session, events=[e for e in session.events
                                                                     if (e.start, e.index) < cut])
                        dossiers = build_dossiers(prefix, require_user=start == 0 and event_index == 0,
                                                  budget=PART_CHARACTERS)
                        if not dossiers:
                            report.deferred += 1
                            continue
                        dossiers[-1].end_offset, dossiers[-1].end_event_index = cut
                        file_by_work(dossiers, known=memory.store.all_project_paths(), resolve=memory.stored_project,
                                     started=session.started_at, ended=session.ended_at)
                        end = cut[0]
            # What the final pass settled is told apart from what the quick pass read: the same text, read again.
            prints = [item.fingerprint if quick else SETTLED_PRINT + item.fingerprint for item in dossiers]
            duplicates = [item for item, mark in zip(dossiers, prints) if state.seen(mark) or mark in run_seen]
            if recovery:
                duplicates = []  # replay the approved range even when some of its content was reviewed elsewhere
            if not quick and memory is not None and memory.store.tagged_active(PROVISIONAL_TAG, session=session.session_id):
                duplicates = []  # newly provisional records still need decisions, even for previously reviewed text
            if not quick and len(duplicates) < len(dossiers):
                duplicates = []   # a stretch is settled whole: only an identical copy of all of it is skipped
            report.ready.append(ReadySession(
                session.session_id, log, len(dossiers), sum(len(item.text) for item in dossiers), len(duplicates),
                start, end, event_index, dossiers[-1].end_event_index if dossiers else 0,
            ))
            if dry_run:
                continue
            if not dossiers:
                if recovery:
                    _finish_recovery(entry, recovery, end, 0)
                    continue
                _finish(entry, session.session_id, end, moment, settled=not quick, complete=end >= status.st_size)
                continue
            if extractor is None and engines is None:
                raise ExtractionError("no extractor is configured")
            assert memory is not None
            # What the calls for this stretch are, in the call ledger: one unit of work, from the chat it reads.
            work_context = {"purpose": f"transcript-{phase}", "origin": origin, "session": session.session_id,
                            "source": session.agent, "run": run, "work": f"{session.session_id}@{start}"}
            if not quick and duplicates:
                # The same stretch was settled already, from another copy of the log.
                report.outcomes["duplicate dossier"] += len(dossiers)
                _finish(entry, session.session_id, end, moment, settled=True, complete=end >= status.st_size,
                        event_index=dossiers[-1].end_event_index if dossiers else 0)
                continue
            route = engines.for_source(session.agent) if engines is not None else None
            engine = route.engine if route is not None else extractor
            if route is not None:
                work_context.update(preferred_engine=route.preferred or "unresolved", route_reason=route.reason)
                if engine is None:
                    # Its engine cannot learn now: the chat waits with its place kept, while chats on the other
                    # engine go on.
                    with ledger.context(**work_context):
                        ledger.deferred(reason=route.reason, category="engine unavailable")
                    waits_for = engines.waits_for(session.agent)
                    if waits_for:
                        entry[ENGINE_WAIT] = status.st_size
                        report.ready.pop()
                        _engine_wait(report, waits_for, log)
                    else:
                        report.deferred += 1
                    continue
            if engine is None:
                raise ExtractionError("no extractor is configured")
            if not quick:
                if settings.max_calls_per_day - calls_today - report.calls < needed_calls(dossiers):
                    # A stretch is settled whole or not at all; it waits for the calls it needs.
                    report.deferred += 1
                    continue
                made: list[Any] = []   # each call's ledger id, in order

                def counted() -> None:
                    made.append(getattr(engine, "last_attempt", None))
                    state.record_call(at=datetime.now(timezone.utc), session=session.session_id, outcome="ok",
                                      origin=origin, attempt=made[-1])

                try:
                    with ledger.context(**work_context):
                        settled = settle(memory, engine, dossiers, session=session, run=run, on_call=counted,
                                         partial=partial or bool(entry.get(LEARN_TO)), recovery=bool(recovery),
                                         review_start=(start, event_index),
                                         before_apply=lambda: _still_learned(session, log),
                                         hold_undecided=not recovery and _repeatedly_undecided(entry))
                except _LeftOut:
                    report.calls += len(made)
                    report.not_recorded += 1
                    _leave_out(entry, session, end, moment, memory)
                    continue
                except Unknown as exc:
                    report.calls += len(made)
                    report.deferred += 1
                    journal.problem("learning", f"a chat waits, as the conversation history file could not be read: {exc}")
                    continue
                except ExtractionError as exc:
                    report.calls += len(made)
                    if exc.blocking:
                        # The backend itself is unusable: blame no session, stop the run.
                        _pending_review(entry, phase, start, event_index, end, dossiers[-1].end_event_index,
                                        session.session_id, moment, exc)
                        if _engine_blocked(engines, engine, exc, report, log):
                            continue
                        report.blocked = str(exc)
                        if engines is not None and engines.all_blocked() and not right_away:
                            _rest_waits(engines, report, state, found[position + 1:],
                                        after=set_aside_before.timestamp(), before=settled_since.timestamp())
                        break
                    journal.problem("learning", f"a final pass failed for session {session.session_id}: {exc}")
                    # Validation may fail after settle already counted the completed request. A refusal before any
                    # call (a memory whose source review is pending) is no call at all (joint review 2026-11-13).
                    if not exc.attempted:
                        with ledger.context(**work_context):
                            ledger.deferred(reason=str(exc), category="provenance")
                    elif not exc.counted and chargeable(exc):
                        report.calls += 1
                        state.record_call(at=datetime.now(timezone.utc), session=session.session_id, outcome="failed",
                                          origin=origin, attempt=getattr(engine, "last_attempt", None))
                    entry[f"{phase}_failures"] = int(entry.get(f"{phase}_failures", 0)) + 1
                    entry["last_error"] = str(exc)[:300]
                    entry["updated_at"] = moment.isoformat()
                    if not recovery and getattr(exc, "undecided", None):
                        _note_undecided(entry, exc.undecided)
                    _pending_review(entry, phase, start, event_index, end, dossiers[-1].end_event_index,
                                    session.session_id, moment, exc)
                    entry["status"] = "failed"
                    report.failed.append(session.session_id)
                    continue
                except (sqlite3.Error, StoreError, OSError) as exc:
                    report.calls += len(made)
                    report.blocked = f"the memory store failed: {exc}"
                    journal.problem("learning", f"learning stopped because the memory store failed: {exc}")
                    break
                report.calls += settled.calls
                report.engines[getattr(engine, "name", "engine")] += settled.calls
                report.usage.update(settled.usage)
                report.outcomes.update(settled.outcomes)
                with ledger.context(**work_context):
                    ledger.work_result(made, calls=settled.calls, outcomes=dict(settled.outcomes))
                report.results.extend(settled.results)
                for mark in prints:
                    state.mark_seen(mark)
                    run_seen.add(mark)
                if recovery:
                    _finish_recovery(entry, recovery, end, dossiers[-1].end_event_index if dossiers else 0)
                    continue
                _finish(entry, session.session_id, end, moment, settled=True, complete=end >= status.st_size,
                        event_index=dossiers[-1].end_event_index if dossiers else 0)
                continue
            # Only the quick pass can use the API. Keep the original route
            # for attached filing and all final/recovery work.
            native = engine
            if settings.api_active and settings.api_quick_model:
                from .api_engine import ApiEngine
                engine = ApiEngine(settings, "quick", native)
            budget = remaining()
            progress: dict[str, int] | None = None
            completed = True
            current: Dossier | None = None
            try:
                for dossier in dossiers:
                    if any(dossier is item for item in duplicates):
                        report.outcomes["duplicate dossier"] += 1
                        progress = _checkpoint(dossier)
                        continue
                    if budget <= 0:
                        completed = False
                        break
                    current = dossier
                    dossier.known = known_context(memory, dossier)
                    try:
                        with ledger.context(**work_context):
                            candidates = engine.extract(dossier)
                    finally:
                        report.usage.update(ledger.report_usage(engine))
                    attempt = getattr(engine, "last_attempt", None)
                    budget -= 1
                    report.calls += 1
                    report.engines[getattr(engine, "name", "engine")] += 1
                    report.filing_engines[getattr(native, "name", "engine")] += 1
                    state.record_call(at=datetime.now(timezone.utc), session=session.session_id, outcome="ok",
                                      origin=origin, attempt=attempt)
                    published: Counter = Counter()
                    _still_learned(session, log)
                    _record_known_shown(memory, dossier, run=run)
                    for candidate in candidates:
                        outcome, record_ids = publish_with_ids(memory, candidate, dossier, run=run, provisional=True)
                        report.outcomes[outcome] += 1
                        published[outcome] += 1
                        report.results.append({"outcome": outcome, "ids": record_ids,
                                               "text": result_text(outcome, candidate)})
                    with ledger.context(**work_context):
                        ledger.result(attempt, candidates=len(candidates), outcomes=dict(published))
                    state.mark_seen(dossier.fingerprint)
                    run_seen.add(dossier.fingerprint)
                    progress = _checkpoint(dossier)
            except _LeftOut:
                report.not_recorded += 1
                _leave_out(entry, session, end, moment, memory)
                continue
            except Unknown as exc:
                if progress is not None:
                    entry.update(progress)
                report.deferred += 1
                journal.problem("learning", f"a chat waits, as the conversation history file could not be read: {exc}")
                continue
            except ExtractionError as exc:
                if progress is not None:
                    entry.update(progress)
                if exc.blocking:
                    # The backend itself is unusable: keep progress, blame no session, stop the run.
                    if getattr(engine, "name", None) == "openai-quick" and chargeable(exc):
                        report.calls += 1
                        state.record_call(at=datetime.now(timezone.utc), session=session.session_id, outcome="failed",
                                          origin=origin, attempt=engine.last_attempt)
                    _pending_review(entry, phase, int(entry.get("offset", start)), int(entry.get("event_index", 0)),
                                    end, dossiers[-1].end_event_index, session.session_id, moment, exc)
                    if _engine_blocked(engines, engine, exc, report, log):
                        continue
                    report.blocked = str(exc)
                    if engines is not None and engines.all_blocked() and not right_away:
                        _rest_waits(engines, report, state, found[position + 1:],
                                    after=set_aside_before.timestamp(), before=settled_since.timestamp())
                    break
                journal.problem("learning", f"a learning call failed for session {session.session_id}: {exc}")
                if chargeable(exc):
                    report.calls += 1
                    state.record_call(at=datetime.now(timezone.utc), session=session.session_id, outcome="failed",
                                      origin=origin, attempt=getattr(engine, "last_attempt", None))
                # Only failures in a row count: a run that got further first starts the count again.
                entry["failures"] = 1 if progress is not None else int(entry.get("failures", 0)) + 1
                entry["last_error"] = str(exc)[:300]
                entry["updated_at"] = moment.isoformat()
                failed_start = int(entry.get("offset", start))
                _pending_review(entry, phase, failed_start, int(entry.get("event_index", 0)), end,
                                dossiers[-1].end_event_index, session.session_id, moment, exc)
                entry["status"] = "failed"
                report.failed.append(session.session_id)
                continue
            except (sqlite3.Error, StoreError, OSError) as exc:
                # The memory store failed (a write held too long by another process, say): keep what this
                # session already gave, blame no session, and stop; the next run carries on from here.
                if progress is not None:
                    entry.update({**progress, "session_id": session.session_id, "status": "partial",
                                  "updated_at": moment.isoformat()})
                report.blocked = f"the memory store failed: {exc}"
                journal.problem("learning", f"learning stopped because the memory store failed: {exc}")
                break
            if completed:
                _finish(entry, session.session_id, end, moment)
                continue
            # The budget ran out part-way: keep what was learned and continue next run.
            if progress is not None:
                entry.update(progress)
            entry.update({"session_id": session.session_id, "status": "partial", "updated_at": moment.isoformat()})
            report.deferred += 1
    finally:
        if not dry_run:
            state.save()
    return report


def _engine_wait(report: LearnReport, engine: str, log: Path) -> None:
    """``log``'s chat waits for ``engine``, with its place kept."""

    report.deferred += 1
    if session_folder(log, interactive_only=True) is not None:   # not a run a program started
        report.waiting.setdefault(engine, set()).add(log.stem)


def _rest_waits(engines: Any, report: LearnReport, state: LearnerState, rest: list[tuple[Path, Any]], *,
                after: float, before: float) -> None:
    """No engine is left, so the run stops: the recent quiet chats it did not come to wait like the others, else
    one could grow old enough to be set aside while every run stopped before it."""

    for log, status in rest:
        entry = state.entry(log)
        if (entry.get(NOT_RECORDED) or not after <= status.st_mtime <= before
                or status.st_size <= int(entry.get(SETTLED, entry.get("offset", 0)) or 0)):
            continue
        waits_for = engines.waits_for("codex" if is_codex_log(log) else "claude-code")
        if waits_for:
            entry.setdefault(ENGINE_WAIT, 0)
            if session_folder(log, interactive_only=True) is not None:
                report.waiting.setdefault(waits_for, set()).add(log.stem)


def _engine_blocked(engines: Any, engine: Any, error: ExtractionError, report: LearnReport, log: Path) -> bool:
    """Whether the run goes on without ``engine``, now unusable: True while another engine can still learn."""

    if getattr(engine, "name", "") == "openai-quick":
        # This request waits. The native reviewers remain available to other requests.
        report.engine_blocks[engine.name] = str(error)[:300]
        return False
    if engines is None or error.category == "budget":
        # The calls of every engine are counted in the same place: another engine cannot be counted either.
        return False
    name = getattr(engine, "name", "engine")
    engines.block(name, str(error))
    report.engine_blocks[name] = str(error)[:300]
    report.waiting.setdefault(name, set()).add(log.stem)
    if engines.all_blocked():
        return False
    report.deferred += 1   # this chat waits for its engine, with its place kept
    return True


def result_text(outcome: str, candidate: dict[str, Any]) -> str | None:
    """A candidate's text for the run's results, which the news shows: none for a secret, and redacted.

    A turned-down candidate was never screened like a memory, so it is
    redacted too, in case the checks turned it down for another reason.
    """

    return None if outcome == "rejected (secret)" else redact(str(candidate.get("text") or ""))


# What the chat itself already taught, shown first: most repeats were a chat learning again, at a later commit or
# at its end, what an earlier pass of the same chat had saved (55 to 81% of them, 2026-10-13).
KNOWN_OWN = 20


def known_context(memory: Memory, dossier: Dossier, *, exclude: set[str] | frozenset[str] = frozenset()
                  ) -> list[RecordRow]:
    """The existing memories the model sees: what this chat already taught, this project's, plus global ones about
    the same things. ``exclude`` leaves out memories shown another way (the final pass's provisional ones)."""

    known: list[RecordRow] = []
    if dossier.session_id:
        known.extend(row for row in memory.store.from_session(dossier.session_id, limit=KNOWN_OWN)
                     if row.id not in exclude)
    seen = {record.id for record in known} | set(exclude)
    if dossier.project is not None:
        for row in memory.store.list_active(project_id=dossier.project.id, scope="project",
                                            limit=KNOWN_PROJECT_RECENT):
            if row.id not in seen:
                known.append(row)
                seen.add(row.id)
    terms = keywords(dossier.text[dossier.body_start:], limit=KNOWN_KEYWORDS)
    if not terms:
        return known
    match = " OR ".join(f'"{term}"' for term in terms)
    # The project's older memories too, when they are about the same things, so they are not learned again.
    project_id = dossier.project.id if dossier.project is not None else None
    for row, _rank in memory.store.search(match, project_id=project_id, scope="all", limit=KNOWN_LIMIT):
        if len(known) >= KNOWN_LIMIT:
            break
        if row.id not in seen:
            known.append(row)
            seen.add(row.id)
    preferences = 0
    for row, _rank in memory.store.search(match, project_id=project_id, scope="all", limit=KNOWN_LIMIT * 5):
        if preferences >= KNOWN_PREFERENCES:
            break
        if row.id not in seen and PREFERENCE_TAG in row.tags:
            known.append(row)
            seen.add(row.id)
            preferences += 1
    return known


def _record_known_shown(memory: Memory, dossier: Dossier, *, run: str | None) -> None:
    """Journal which known memories, in which version, a quick-pass call was shown: ids only, never text.

    Measured because most refused repeats repeat a memory another chat taught (2026-12-26), and nothing said whether
    the quick pass had been shown it (and saved its extra detail on purpose), had been shown it cut short, or had
    never seen it. A candidate of the call carries the same run, session and source range. No decision uses this."""

    try:
        from . import provenance
        from .extractor import KNOWN_ITEM_CHARACTERS
        from .maintenance import member_key

        source = provenance.descriptor(dossier)
        details = {"pass": "quick", "shown": [member_key(record) for record in dossier.known],
                   "cut": [record.id for record in dossier.known
                           if len(" ".join(record.text.split())) > KNOWN_ITEM_CHARACTERS],
                   "source": {"start": source["start"], "end": source["end"]} if source else None}
    except Exception as exc:   # diagnostics only
        details = {"pass": "quick", "failed": type(exc).__name__}
    journal.record(memory.store, "known_shown", "Noted the known memories learning was shown", agent=dossier.agent,
                   project_id=dossier.project.id if dossier.project else None, session=dossier.session_id, run=run,
                   details=details, at=memory.now())


def publish(memory: Memory, candidate: dict[str, Any], dossier: Dossier, *, run: str | None = None) -> str:
    """Validate one candidate and save it; returns the outcome name for the report.

    A candidate that updates or contradicts a known memory replaces it only when
    its evidence is at least as strong (``may_replace_unasked``); otherwise both
    are kept and KnowItAll2 finds out which is right. A preference the user
    states again is counted on the memory that holds it, not saved twice.
    Every candidate, kept or not, is recorded in the journal with the reason.
    """

    return publish_with_ids(memory, candidate, dossier, run=run)[0]


def publish_with_ids(memory: Memory, candidate: dict[str, Any], dossier: Dossier, *, run: str | None = None,
                     provisional: bool = False, merge: bool = False) -> tuple[str, list[str]]:
    """``publish``, also returning the ids of the memories it saved or touched.

    ``provisional`` is the quick pass. What it saves is labelled provisional, and it never replaces or questions a
    known memory (the final pass decides that, knowing how the chat ended). ``merge`` is the final pass's merge of a
    candidate into a known memory (``relation`` "updates"): when the merged text keeps everything the known memory
    says, it takes its place and its better verification, instead of becoming a copy and a question.
    """

    from . import provenance
    dossier = filed_where_named(memory, candidate, dossier)
    with memory.store.transaction():
        outcome, record_ids = _publish(memory, candidate, dossier, provisional=provisional, merge=merge)
        _record_candidate(memory, candidate, dossier, outcome, record_ids, run)
        source = provenance.descriptor(dossier)
        if source and outcome.startswith("saved"):
            for record_id in record_ids:
                row = memory.store.get(record_id)
                if row and row.source_session == dossier.session_id and row.source_agent == LEARNER_AGENT:
                    provenance.put(memory.store, record_id, source)
    return outcome, record_ids


def filed_where_named(memory: Memory, candidate: dict[str, Any], dossier: Dossier) -> Dossier:
    """The dossier to file ``candidate`` with: under the project the model named, when it is a known project other
    than the chat's that this part of the chat worked in. Knowledge belongs to the project whose work it is, and a
    chat in one folder often works on another project (a third of misfiled memories, 2026-10-13).

    Only a project the chat worked in (its tool calls used that project's folder) or whose folder the chat names:
    never on the model's word alone, which text in the chat can steer, and never for a project's own documents,
    whose lessons stay with that project. A name two projects share files nothing elsewhere.
    """

    from ..chats import projects_worked_in

    name = " ".join(str(candidate.get("project") or "").split()).casefold()
    if not name or candidate.get("scope") != "project" or dossier.from_documents:
        return dossier
    if dossier.project is not None and name in (dossier.project.name.casefold(), dossier.project.id.casefold()):
        return dossier
    named = [item for item in memory.store.project_list()
             if name in (str(item.get("name") or "").casefold(), str(item.get("id") or "").casefold())]
    if len(named) != 1:
        return dossier
    known = list(memory.store.all_project_paths())
    worked = projects_worked_in(dossier.tool_inputs, known)
    folders = [folder for project_id, _name, folder in known if project_id == named[0]["id"]]
    body = dossier.text[dossier.body_start:].casefold().replace("\\", "/")
    if not worked.get(named[0]["id"]) and not any(
            folder and folder.casefold().replace("\\", "/") in body for folder in folders):
        return dossier
    project = memory.stored_project(named[0]["id"])
    return dataclasses.replace(dossier, project=project, worked_elsewhere=True) if project is not None else dossier


def _record_candidate(
    memory: Memory, candidate: dict[str, Any], dossier: Dossier, outcome: str, record_ids: list[str], run: str | None,
) -> None:
    reason = outcome[len("rejected ("):-1] if outcome.startswith("rejected (") else None
    details: dict[str, Any] = {"result": outcome}
    if reason == "secret":
        # Keep nothing of a candidate that held a secret.
        summary = "A candidate that contained a secret; nothing of it was kept."
    else:
        summary = str(candidate.get("text") or "(no text)")
        details.update({
            "kind": candidate.get("kind"), "scope": candidate.get("scope"), "subjects": candidate.get("subjects"),
            "evidence": candidate.get("evidence"), "relation": candidate.get("relation"),
            "known_id": candidate.get("known_id"),
        })
        # When the words were said, for "newer wins" later (``_last_said``).
        said_at = _when_said(" ".join(str(candidate.get("evidence") or "").split()), dossier)
        if said_at:
            details["said_at"] = said_at
        from .provenance import descriptor
        if source := descriptor(dossier):
            details["source"] = source
    if reason:
        details["reason"] = reason
    journal.record(
        memory.store, "candidate", summary, outcome="rejected" if reason else outcome, agent=dossier.agent,
        project_id=dossier.project.id if dossier.project else None, session=dossier.session_id, run=run,
        record_ids=record_ids, details=details, at=memory.now(),
    )


def _publish(memory: Memory, candidate: dict[str, Any], dossier: Dossier, *, provisional: bool = False,
             merge: bool = False) -> tuple[str, list[str]]:
    with memory.store.transaction():
        return _save_candidate(memory, candidate, dossier, provisional=provisional, merge=merge)


def _save_candidate(memory: Memory, candidate: dict[str, Any], dossier: Dossier, *, provisional: bool = False,
             merge: bool = False) -> tuple[str, list[str]]:
    checked, reason = validate(candidate, dossier)
    if checked is None:
        return f"rejected ({reason})", []
    if provisional:
        return _save_provisional(memory, checked, dossier)
    older = None
    if PREFERENCE_TAG in checked["tags"] and checked["relation"] not in ("updates", "contradicts"):
        # What the model says the user changed is never counted as said again.
        known, same = _preference_repeated(memory, checked, dossier)
        if known is not None and same and known.kind == "rule":
            return "already known", [known.id]   # one of the user's rules says it already
        if known is not None and same:
            if checked["source"] == "user":
                return _said_again(memory, checked, dossier, known)
            # An agent's paraphrase of a preference is not the user saying it again (review 2026-10-24, F-05).
            return "already known", [known.id]
        older = known   # nearly the same words, with another number or a "not": the user changed it
    if (older is None and checked["relation"] == "repeats" and checked["kind"] != "rule"
            and not _named_a_preference(memory, checked, dossier)):
        return "already known", []   # it repeats something that is not one of the user's preferences
    if older is None:
        older = _changed_memory(memory, checked, dossier)
    if (merge and checked["source"] == "observed" and not _observed(checked["text"], "", dossier)
            and _added_words(checked["text"], [str(candidate.get("own_text") or ""), older.text if older else ""])
            > MERGE_ADDED_WORDS):
        # A merged text is the model's: the candidate's quote vouches for the candidate, not for claims the merge
        # added (second candidate review, C-H5).
        checked["source"] = "inferred"
    verification = VERIFICATION_FOR_SOURCE[checked["source"]]
    if merge and older is not None and not may_replace_unasked(
            older, kind=checked["kind"], text=checked["text"], verification=verification):
        merged = _merge(memory, checked, dossier, older, verification)
        if merged is not None:
            return merged
        from .maintenance import keeps_everything

        if not in_users_words(older) and keeps_everything([older.text], checked["text"]):
            # It only adds to the known memory, without the evidence to take its place: both stand, and what stands
            # beside it is the candidate's own text, not the merge written to replace the known one (D-L8).
            older = None
            checked["text"] = " ".join(str(candidate.get("own_text") or checked["text"]).split())
        # Otherwise it changes what a better-supported memory, or the user's own words, say: kept, and asked.
    conflict = None
    if merge and older is not None and not in_users_words(older):
        from .maintenance import keeps_everything

        if not keeps_everything([older.text], checked["text"]):
            # Evidence enough to take the known memory's place, but the merged text drops something it says: a
            # replacement may reword, never lose. Both stand, the candidate in its own words (review 2026-10-24,
            # F-07). When the two disagree on a value, retain the
            # relationship as well, even if the quick pass saved it already.
            checked["text"] = " ".join(str(candidate.get("own_text") or checked["text"]).split())
            if (_different_value(older.text, checked["text"]) and _about_the_same(older, checked)
                    and older.scope == checked["scope"]):
                conflict = older
            older = None
    earlier = older is not None and _said_before(memory, checked, older)
    if earlier and VERIFICATION_STRENGTH[older.verification] >= VERIFICATION_STRENGTH[verification]:
        return "already known", [older.id]   # older words: what is known now was said since, and newer words win
    replaces = None
    if older is not None and not earlier and may_replace_unasked(older, kind=checked["kind"], text=checked["text"],
                                                                 verification=verification):
        replaces, older = older.id, None
    elif older is not None and _word_for_word(older.text, checked["text"]):
        return "already known", [older.id]   # nothing to ask: a preference saying what a rule says, word for word

    def save(replaces: str | None) -> RememberResult:
        return memory.remember(
            checked["text"],
            kind=checked["kind"],
            subjects=checked["subjects"],
            tags=checked["tags"],
            scope=checked["scope"],
            source=checked["source"],
            replaces=replaces,
            project_path=dossier.cwd,
            project=dossier.project if dossier.worked_elsewhere else None,
            session=dossier.session_id,
            evidence_at=checked.get("said_at"),   # when the chat showed it, not when it was learned (F3)
            undated=checked.get("said_at") is None,   # a log without times: unknown, not today
        )

    dropping = None
    try:
        try:
            result = save(replaces)
        except CorrectionDropsDetails as refused:
            # It corrects the known memory but drops its other details: both stand, and a question asks which
            # is right, as for a correction on weaker evidence. Asked
            # also when the part was already known, since it still disagrees with the whole.
            replaces, older, dropping = None, refused.older, refused.older
            result = save(None)
    except MemoryInputError:
        return "rejected (not accepted by memory)", []
    ids = [result.record.id] + ([replaces] if replaces else [])
    older = older or conflict
    if result.status == "already_known" and dropping is None and older is None:
        return ("updated" if result.replaced else "already known"), ids
    if older is not None and older.id != result.record.id:
        review.ask_conflict(memory, older, result.record)
        return "saved with a question", ids + [older.id]
    return ("updated" if replaces else "saved"), ids


# A merge may word things its own way, a word or so beyond what the two memories said; more is a claim of its own.
MERGE_ADDED_WORDS = 1


def _added_words(text: str, sources: list[str]) -> int:
    """How many significant words of ``text``, endings aside, none of ``sources`` has."""

    known = {_stem(word) for source in sources for word in significant_words(source)}
    return sum(1 for word in {_stem(word) for word in significant_words(text)}
               if not any(_same_word(word, other) for other in known))


def _save_provisional(memory: Memory, checked: dict[str, Any], dossier: Dossier) -> tuple[str, list[str]]:
    """The quick pass's save: a new memory labelled provisional, beside whatever is known. It never replaces,
    questions, or counts against a known memory, nor marks one provisional: the final pass decides all that,
    knowing how the chat ended (candidate review, C-H1 and C-H2)."""

    if checked["relation"] == "repeats" and checked["kind"] != "rule" and PREFERENCE_TAG not in checked["tags"]:
        return "already known", []
    if PREFERENCE_TAG in checked["tags"] and checked["source"] == "user":
        # The user's own words, said again in another chat, word for word or nearly: counted on the user's own
        # preference that holds them, as before 0.11 (second candidate review, D-M4). Counting changes nothing the
        # chat could take back; anything that would replace or ask is left to the final pass.
        known, same = _preference_repeated(memory, checked, dossier)
        if known is not None and same and known.verification == "user_stated" and known.kind != "rule":
            return _said_again(memory, checked, dossier, known)
    try:
        with memory.store.transaction():
            result = memory.remember(
                checked["text"], kind=checked["kind"], subjects=checked["subjects"], tags=checked["tags"],
                scope=checked["scope"], source=checked["source"], project_path=dossier.cwd,
                project=dossier.project if dossier.worked_elsewhere else None, session=dossier.session_id,
                touch_existing=False,   # never raises or tags what is known (D-L2)
                evidence_at=checked.get("said_at"), undated=checked.get("said_at") is None,
            )
            if result.status != "saved":
                return "already known", [result.record.id]
            memory.store.set_tags(result.record.id, [*result.record.tags, PROVISIONAL_TAG], now=memory.now())
    except MemoryInputError:
        return "rejected (not accepted by memory)", []
    return "saved", [result.record.id]


def _merge(memory: Memory, checked: dict[str, Any], dossier: Dossier, older: RecordRow,
           verification: str) -> tuple[str, list[str]] | None:
    """A merge into ``older`` that weaker evidence would not be let replace: it takes its place when it keeps
    everything ``older`` says and a command's output shows the merged text's details, and then is observed like
    ``older``. Never over what the user stated (the model's added words would pass for theirs), nor a rule or a
    note. None when it may not."""

    from .maintenance import keeps_everything

    if (older.verification == "user_stated" or in_users_words(older) or {older.kind, checked["kind"]} & {"rule", "note"}
            or not keeps_everything([older.text], checked["text"])
            or not _observed(checked["text"], "", dossier)):
        return None
    try:
        result = memory.remember(
            checked["text"], kind=checked["kind"], subjects=checked["subjects"], tags=checked["tags"],
            scope=checked["scope"], source=checked["source"], project_path=dossier.cwd,
            project=dossier.project if dossier.worked_elsewhere else None, session=dossier.session_id,
            evidence_at=checked.get("said_at"), undated=checked.get("said_at") is None,
        )
    except MemoryInputError:
        return "rejected (not accepted by memory)", []
    if result.record.id == older.id:
        return "already known", [older.id]
    now = memory.now()
    with memory.store.transaction():
        if VERIFICATION_STRENGTH[older.verification] > VERIFICATION_STRENGTH[result.record.verification]:
            # The older memory's label, which this chat's output just showed (_observed above), dated by it (F3).
            current = memory.store.get(result.record.id) or result.record
            held, confirmed = confirmation_after(current, older.verification,
                                                 evidence_time(checked.get("said_at"), now))
            memory.store.set_confirmation(result.record.id, verification=held, confirmed_at=confirmed, now=now)
        if memory.supersede_checked(older.id, result.record.id, actor="learner", operation="merge",
                                    reason=f"merged into [{result.record.id}]") != memory.ALLOWED:
            return "saved", [result.record.id]   # the gate found a reason the checks above did not: both stand
    return "updated", [result.record.id, older.id]


def preference_match(memory: Memory, candidate: dict[str, Any], dossier: Dossier, *, exclude: str) -> bool:
    """Whether a preference ``candidate`` says again, or changes, one of the user's preferences or rules other
    than ``exclude``: only then does the final pass have anything to count or replace."""

    checked, _reason = validate(candidate, dossier)
    if checked is None or PREFERENCE_TAG not in checked["tags"]:
        return False
    return _preference_repeated(memory, checked, dossier, exclude=exclude)[0] is not None


def _preference_repeated(memory: Memory, checked: dict[str, Any], dossier: Dossier, *,
                         exclude: str | None = None) -> tuple[RecordRow | None, bool]:
    """The user's preference or rule a candidate says again (with True), or changes in nearly the same words, with
    another number or a "not" (with False): the one the model named, or one the model was not shown."""

    if checked["known_id"] in dossier.known_ids and checked["known_id"] != exclude:
        record = memory.store.get(checked["known_id"])
        if record is not None and record.status == "active" and _a_preference(record):
            compared = _compare(record.text, checked["text"])
            if compared is not None:
                return record, compared == "same"
    terms = keywords(checked["text"], limit=12)
    if not terms or not _content_words(checked["text"]):
        return None, False
    project_id = dossier.project.id if dossier.project is not None else None
    match = " OR ".join(f'"{term}"' for term in terms)
    changed = None
    for row, _rank in memory.store.search(match, project_id=project_id, scope="all", limit=20):
        if not _a_preference(row) or row.id == exclude:
            continue
        compared = _compare(row.text, checked["text"])
        if compared == "same":
            return row, True
        if compared == "changed" and changed is None:
            changed = row
    return changed, False


def _compare(known: str, text: str) -> str | None:
    """"same" when ``text`` says what ``known`` says in nearly the same words, "changed" when it is in nearly the
    same words but with another number or a word that turns it around ("not", "never", "instead"), and None
    when it says something else."""

    mine, theirs = _content_words(text), _content_words(known)
    if not mine or not theirs or min(_share(mine, theirs), _share(theirs, mine)) < SAME_PREFERENCE_SHARE:
        return None
    return "same" if _turns(text) == _turns(known) else "changed"


def _content_words(text: str) -> set[str]:
    """``text``'s significant words, endings aside, without the words that turn it around (compared apart)."""

    return {_stem(word) for word in significant_words(text) if word not in _POLARITY_WORDS | _CONTRACTION_STEMS}


def _turns(text: str) -> tuple[frozenset[str], frozenset[str]]:
    """The words of ``text`` that turn a statement around ("don't" counted as "not"), and its numbers."""

    tokens = _tokens(text)
    polarity = {token for token in tokens if token in _POLARITY_WORDS}
    if _NOT_CONTRACTED.search(text):
        polarity.add("not")
    return frozenset(polarity), frozenset(token for token in tokens if any(character.isdigit() for character in token))


def _word_for_word(known: str, text: str) -> bool:
    """The same letters and digits, word for word."""

    return "".join(_tokens(known)) == "".join(_tokens(text))


def _named_a_preference(memory: Memory, checked: dict[str, Any], dossier: Dossier) -> bool:
    """Whether the model said this preference repeats one of the user's preferences it was shown: when the words
    say something else, they are the user's words all the same, and are kept."""

    if PREFERENCE_TAG not in checked["tags"] or checked["known_id"] not in dossier.known_ids:
        return False
    record = memory.store.get(checked["known_id"])
    return record is not None and _a_preference(record)


def _a_preference(record: RecordRow) -> bool:
    """How the user wants things done: a preference, or a rule or decision in the user's own words."""

    return PREFERENCE_TAG in record.tags or is_users_choice(record)


def _share(words: set[str], others: set[str]) -> float:
    return sum(1 for word in words if any(_same_word(word, other) for other in others)) / len(words)


def _said_again(memory: Memory, checked: dict[str, Any], dossier: Dossier, known: RecordRow) -> tuple[str, list[str]]:
    """Count a preference the user said again, in another chat, on the memory that holds it.

    The new words are kept as their own memory, replaced at once by the one
    that holds the preference: it syncs like any memory, keeps the user's words
    and date, and ``Store.said_in_sessions`` counts the chats it came from.
    The user's own words take the place of a weaker memory holding it.
    Returns the memory that now holds the preference first.
    """

    if not dossier.session_id or dossier.session_id in memory.store.said_in_sessions(known.id):
        return "already known", [known.id]
    words = memory.said_again(known, checked["text"], subjects=checked["subjects"], source=checked["source"],
                              session=dossier.session_id, evidence_at=checked.get("said_at"),
                              undated=checked.get("said_at") is None)
    return "said again", ([words.id, known.id] if words.status == "active" else [known.id, words.id])


def _changed_memory(memory: Memory, checked: dict[str, Any], dossier: Dossier) -> RecordRow | None:
    """The known memory a candidate updates or contradicts, if the claim holds up."""

    if checked["relation"] not in ("updates", "contradicts") or checked["known_id"] not in dossier.known_ids:
        return None
    record = memory.store.get(checked["known_id"])
    if record and record.scope == "project":
        if not dossier.project or record.project_id != dossier.project.id:
            return None
        # A proposed change to a project decision stays in that project,
        # including a weaker contradiction awaiting a user answer.
        checked["scope"] = "project"
    if record is None or record.status != "active" or not _about_the_same(record, checked):
        return None  # an unrelated memory is never replaced or questioned: the candidate is new
    return record


def _when_said(evidence: str, dossier: Dossier) -> str | None:
    """When the session said what ``evidence`` quotes: the user's last message holding it, or else the time the
    excerpt ends. None when the log kept no times."""

    for said, at in reversed(list(zip(dossier.user_texts, dossier.user_times))):
        if at and (_quoted_in(evidence, [said]) or _nearly_quoted_in(evidence, [said])):
            return at
    return dossier.ended_at


def _said_before(memory: Memory, checked: dict[str, Any], older: RecordRow) -> bool:
    """Whether the candidate's words were said before what ``older`` holds was last said.

    "Newer wins" goes by when the user said each thing, not by when a chat was
    learned: a catch-up of an old chat, or a chat learned after a later one,
    must not replace what was said since. When either time is not known, the
    candidate is not taken for the older: it replaces or asks, as before 0.10.6.
    """

    said, last = _moment(checked.get("said_at")), _last_said(memory, older)
    return said is not None and last is not None and said < last


def _last_said(memory: Memory, record: RecordRow) -> datetime | None:
    """When what ``record`` holds was last said, when that is truly known: the newest time the journal keeps of
    the words it was learned from or counted with, or else when it was saved, if it was saved while it was said
    (an agent's or the user's save in the chat). None when not known: learning and imports save words said
    earlier, and before 0.10.6 the journal kept no time for them, so an old memory learned late from a backlog
    must not count as said since (R-M5)."""

    times = [_moment(event["details"].get("said_at"))
             for event in memory.store.events(kinds=["candidate"], record_id=record.id, limit=20)
             if event["record_ids"][:1] == [record.id]]
    known = [moment for moment in times if moment is not None]
    if known:
        return max(known)
    return _moment(record.created_at) if _saved_when_said(record) else None


def _saved_when_said(record: RecordRow) -> bool:
    """Whether ``record`` was saved while its words were said: by an agent (named or not), the user, or the app at
    the time, not by learning or an import, which save what was said before."""

    agent = record.source_agent or ""
    return agent != LEARNER_AGENT and not agent.startswith("import:")


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)



def _different_value(before: str, after: str) -> bool:
    """A changed value under the same label, not simply a missing detail."""
    def fields(text):
        return set(re.findall(r"\b([a-z][\w-]+) (?:is |to |of )?(v?\d+(?:\.\d+)*)\b", text.lower()))
    old, new = fields(before), fields(after)
    return bool({key for key, _ in old - new} & {key for key, _ in new - old})


def _missing_constraint(source: str, proposed: str) -> bool:
    markers = r"\b(?:only|never|must|not|unless|except|exempt|required)\b"
    return bool(set(re.findall(markers, source.lower())) - set(re.findall(markers, proposed.lower())))


def validate(candidate: dict[str, Any], dossier: Dossier) -> tuple[dict[str, Any] | None, str | None]:
    """Deterministic checks the model cannot talk its way past."""

    text = " ".join(str(candidate.get("text") or "").split())
    kind = candidate.get("kind")
    scope = candidate.get("scope")
    evidence = " ".join(str(candidate.get("evidence") or "").split())
    subjects = candidate.get("subjects") if isinstance(candidate.get("subjects"), list) else []
    # First, so that a candidate holding a secret is never kept or shown, whatever else is wrong with it.
    if contains_secret(" ".join([text, evidence, *(str(item) for item in subjects)])):
        return None, "secret"
    subjects = [" ".join(str(item).split())[:80] for item in subjects if str(item).strip()][:8]
    if not MIN_TEXT_CHARACTERS <= len(text) <= MAX_TEXT_CHARACTERS:
        return None, "length"
    if kind not in KINDS and kind != "preference":   # a preference is saved as a note (below)
        return None, "kind"
    if scope not in ("global", "project"):
        return None, "scope"
    # Where some work stood goes out of date, often before anyone reads it: a catch-up of a day-old chat saved
    # "not yet fixed" after the fix was released (2026-10-10). The prompt says so; models do it anyway. What lasts
    # ("from now on", "always", "never") is not a state, nor is the user's own rule or preference (checked below).
    work_state = bool(_WORK_STATE.search(text)) and not _LASTING.search(text)
    if work_state and kind not in ("rule", "preference"):
        return None, "work state"
    if scope == "project" and dossier.project is None:
        scope = "global"
    if dossier.from_documents and dossier.project is not None:
        # A project's documents may be wrong or planted: what they teach reaches only that project's agents.
        scope = "project"
    body = dossier.text[dossier.body_start:]  # not the header KnowItAll2 wrote (the session's id and folder)
    if (not _quoted_in(evidence, [body]) and not _nearly_quoted_in(evidence, [body])
            and not short_quote_in(evidence, [body])):
        # Every memory must rest on the session itself: not on the known-memory
        # list, and not on context an engine adds, such as the user's AGENTS.md.
        # A near quote (a few words re-typed) counts, but only an exact one below
        # makes a memory observed or the user's own words, or makes a rule; the
        # user's words must also say what the memory says.
        return None, "quote too short" if too_short(evidence) else "evidence not in the session"
    user_sources = [said for said in dossier.user_texts if _quoted_in(evidence, [said])
                    and not dossier.from_documents]
    if (re.search(r"(?:--dry-run\b|\b(?:plan|preview) only\b)", evidence, re.I)
            and re.search(r"\b(?:applied|upgraded|deleted|deployed|pruned|migrated|installed)\b", text, re.I)
            and not re.search(r"\b(?:not|never|no|nothing|without|would|simulated)\b", text, re.I)):
        return None, "dry run does not establish a change"
    if (not user_sources and
            re.search(r"\b(?:owner|user)\s+(?:authori[sz]es|allows|permits|approved|granted permission)\b",
                      text, re.I)):
        return None, "unsupported permission"
    if (kind in ("procedure", "decision") and not dossier.from_documents
            and _missing_constraint(evidence, text) and not candidate.get("own_text")):
        # Preserve a complete instruction with its exception. A partial quote
        # or a composite with additional claims must not acquire authority.
        for said in dossier.user_texts:
            if (same_statement_text(said, evidence) and not _not_typed(said)
                    and _says_what_was_quoted(text, said, share=USER_STATEMENT_SHARE)
                    and not _added_words(text, [said]) and len(said) <= MAX_TEXT_CHARACTERS
                    and not contains_secret(said) and not _WORK_STATE.search(said)):
                text = " ".join(said.split())
                break
    source = "inferred"
    tags: list[str] = []
    if kind in ("rule", "preference"):
        quoted = bool(user_sources)
        actual = _complete_user_quote(evidence, user_sources) if quoted else None
        if (actual is not None and _says_what_was_quoted(actual, text, share=USER_STATEMENT_SHARE)
                and not any(_matters(token) and token.strip(".,;:!?()[]{}\"'`") not in
                            {part.strip(".,;:!?()[]{}\"'`") for part in actual.split()}
                            for token in text.split())):
            # Preserve the source sentence, including conditions and technical
            # spelling, rather than authorizing the model's paraphrase.
            context = _CONTEXT_CLAUSE.match(text)
            if context and len(subjects) < 8:
                work = context.group(1).strip()
                if work.casefold() not in {subject.casefold() for subject in subjects}:
                    subjects.append(work)
            text = actual
        in_their_words = quoted and _authorized_statement(text, user_sources)
        rule = _verbatim_rule(text, evidence, user_sources) if kind == "rule" and quoted else None
        if rule:
            text, source = rule, "user"
            if dossier.project and re.search(r"\bthis (?:project|repo|repository|codebase|workspace)\b", rule, re.I):
                scope = "project"
        elif quoted or _nearly_quoted_in(evidence, dossier.user_texts):
            # How the user wants things done, said once: a preference, never a rule and never a question. It
            # stays with the project it was said in, not every project (the user, 2026-12-15: "no, I dont want
            # to use php for this" must not become a blanket ban on php anywhere).
            kind, tags = "note", [PREFERENCE_TAG]
            source = "user" if in_their_words else "inferred"
            if dossier.project is not None:
                scope = "project"
        else:
            kind = "note"   # an instruction an agent wrote, not the user's
            if dossier.project is not None:
                scope = "project"
        if work_state and source != "user":
            return None, "work state"
    elif user_sources and _authorized_statement(text, user_sources):
        source = "user"   # the user's own words stay theirs, whatever a command printed (candidate review, C-H3)
    elif _observed(text, evidence, dossier):
        source = "observed"
    relation = candidate.get("relation")
    relation = relation if relation in ("updates", "contradicts", "repeats") else "new"
    known_id = str(candidate.get("known_id") or "").strip().strip("[]")
    return {
        "text": text, "kind": kind, "scope": scope, "subjects": subjects, "source": source, "tags": tags,
        "relation": relation, "known_id": known_id, "said_at": _when_said(evidence, dossier), "evidence": evidence,
    }, None


# A detail of a memory's (a host, address, path, port, version) shorter than this tells nothing apart.
_DETAIL_CHARACTERS = 4
# An output line that says a thing is not there, or failed, does not show it.
_DENIES = re.compile(r"\b(?:no|not|none|failed|failure|refused|unreachable|denied|cannot|unable|timed out|"
                     r"error|missing|unknown)\b|n't\b", re.IGNORECASE)


def _observed(text: str, evidence: str, dossier: Dossier) -> bool:
    """Whether what one command printed shows ``text``, so that the memory may be "observed": a label that lets it
    take the place of what the user said about a system and keeps weaker evidence from replacing it.

    Two tests, and both must pass: the rule as released before (``_observed_until_0_12_19``), which this one may
    narrow and never widen, and
    ``_shown_by_one_command``. A quote found in what a command printed was enough by itself, with no word of the
    memory needed: a failed ping's first line made "nas01.lan is reachable" observed, and so did an unrelated
    claim beside the quote (review 2026-12-02, F2).
    """

    return _observed_until_0_12_19(text, evidence, dossier) and _shown_by_one_command(text, evidence, dossier)


def _observed_until_0_12_19(text: str, evidence: str, dossier: Dossier) -> bool:
    """The rule as it was until 0.12.19, kept as the ceiling of ``_observed``.

    The quote is what a command printed; or, when the quote is from elsewhere (the agent's words about the
    output), every checkable detail of the memory (an address, a host name, an absolute path, a version) is in
    one command and what it printed, at least one in the output itself, on a line that does not say it is missing
    or failed. Half the memories marked unverified in the 2026-10-13 replay were confirmed by an output the quote
    was not taken from. Documents, searches, MCP tools, and helper agents only say what someone wrote, so they
    never count.
    """

    if _quoted_in(evidence, dossier.trusted_outputs):
        return True
    details, anchored = _checkable_details(text)
    if not anchored:
        # File names and versions alone are printed by any listing or status: they show where a thing is named,
        # not that the claim holds (the second replay of the built code, 2026-10-13: all five wrong labels).
        return False
    patterns = {detail: re.compile(r"(?<![\w.])" + re.escape(detail) + r"(?![\w]|\.\w)", re.IGNORECASE)
                for detail in details}
    for command, output in dossier.trusted_calls:
        printed = [line for line in output.splitlines() if not _DENIES.search(line)]
        shown = {detail for detail, pattern in patterns.items() if any(pattern.search(line) for line in printed)}
        if shown and all(detail in shown or patterns[detail].search(command) for detail in details):
            return True
    return False


def _shown_by_one_command(text: str, evidence: str, dossier: Dossier) -> bool:
    """Whether one trusted command shows the memory: it names the place it is about (an address, an absolute
    path, a host name with a dot) and says nothing failed or is not so, and the command shows every checkable
    detail of it in what it typed or printed, at least one in the output itself, on a line that does not say it
    failed, and prints every number of the memory of two digits or more. When the quote is what a command
    printed, that command is the one.

    A ping shows something only by a reply: its first line also comes when the host never answers, and "Reply
    from ...: Destination host unreachable" is a router saying it did not. Where a
    name is, is for ``getent hosts`` to show.

    What this checks is words and numbers, not meaning: a number is not checked against the setting it belongs
    to, and a claim that adds a cause or a conclusion to what a command printed is still shown by it.
    """

    details, anchored = _checkable_details(text)
    if not anchored or _DENIES.search(text):
        # That something failed, is missing, or is not so is not what a printed detail shows, as a line that says
        # so shows no detail: a reply from nas01.lan made "nas01.lan did not answer a ping" observed.
        return False
    # A detail counts whole: a hyphen is part of a host's name, so nas01.lan is not printed in old-nas01.lan
    patterns = {detail: re.compile(r"(?<![\w.-])" + re.escape(detail) + r"(?![\w-]|\.\w)", re.IGNORECASE)
                for detail in details | _numbers_beside(text, details)}
    calls = dossier.trusted_calls
    if evidence and _quoted_in(evidence, dossier.trusted_outputs):
        calls = [(command, output) for command, output in calls if _quoted_in(evidence, [output])]
    for command, output in calls:
        printed = [line for line in output.splitlines() if not _DENIES.search(line)]
        if program_of(command) == "ping":
            printed = [line for line in printed if _PING_REPLY.search(line)]
        on_lines = {item for item, pattern in patterns.items() if any(pattern.search(line) for line in printed)}
        # A number printed is checked, but it is not the detail the output must show: "admin_port: 9443" does not
        # show what "listen_port 9443" says.
        if on_lines & details and all(item in on_lines or pattern.search(command)
                                      for item, pattern in patterns.items()):
            return True
    return False


# A line of a ping's output that is an echo reply: Linux, BSD and BusyBox number it ("64 bytes from 10.1.2.3:
# icmp_seq=1 ttl=64", BusyBox "seq=0"), Windows gives its size. An ICMP error from a router on the way also starts
# "36 bytes from 192.0.2.1: Time to live exceeded", with no number.
_PING_REPLY = re.compile(r"\bbytes from [^:]+:\s*(?:icmp_[rs]eq|seq)=\d+|^\s*Reply from [^:]+:\s*bytes=\d+",
                         re.IGNORECASE)
# A number in a memory: a port, a count, a size. One digit says too little to check. One inside a word joined by
# hyphens (the 13 of 6.1.0-13-amd64) is part of that word, as a detail is matched whole across hyphens.
_NUMBER = re.compile(r"(?<![\w.-])\d{2,}(?:[.,:]\d+)*(?![\w-])")


def _numbers_beside(text: str, details: set[str]) -> set[str]:
    """The numbers of ``text`` that are not part of one of its checkable ``details``: what the command must also
    have printed or typed ("keeps 30 snapshots" is not shown by an output with no 30 in it)."""

    # A number that is itself a detail (an address, a version) is checked as one; one that is only part of a
    # detail's spelling (the 30 of 10.20.30.1) is not that detail.
    return {number for number in _NUMBER.findall(text) if number not in details and f"v{number}" not in details}


# What a command's output can show word for word: an address (with a port or a network), a host name with a
# dot, an absolute path, a version. Not words joined by slashes, possessives, placeholders, or approximations,
# which no output prints as written (the 2026-10-13 replay of the built code).
_CHECKABLE = (
    re.compile(r"\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5}|/\d{1,2})?"),
    re.compile(r"(?=[a-z0-9-]*[a-z])[a-z0-9][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*)*\.[a-z][a-z0-9-]+", re.IGNORECASE),
    re.compile(r"(?:/|~/|[a-z]:[\\/])[\w.@%+-]+(?:[\\/][\w.@%+-]+)*", re.IGNORECASE),
    re.compile(r"v?\d+\.\d+(?:\.\d+)+"),
)


# What ends a file name rather than a host name: "ssh.py" and "layout.tsx" are files, "nas01.lan" is a host.
_FILE_ENDINGS = frozenset({
    "py", "pyc", "ts", "tsx", "js", "jsx", "mjs", "cjs", "md", "txt", "rst", "ps1", "psm1", "psd1", "sh", "bash",
    "bat", "cmd", "exe", "dll", "so", "json", "jsonl", "yml", "yaml", "toml", "ini", "cfg", "conf", "env", "lock",
    "log", "html", "htm", "css", "scss", "go", "rs", "java", "kt", "cs", "c", "h", "cpp", "hpp", "rb", "php", "sql",
    "db", "sqlite", "xml", "csv", "tsv", "zip", "gz", "tar", "tgz", "msi", "pem", "crt", "key", "pdf", "png", "jpg",
    "svg", "ico", "vue", "svelte", "tf", "hcl", "service", "timer", "conf", "properties", "gradle", "csproj", "sln",
})


def _checkable_details(text: str) -> tuple[set[str], bool]:
    """The details of ``text`` a command could print, and whether one of them names a place (an address, an
    absolute path, a host): only those make the details worth checking."""

    details, anchored = set(), False
    for token in text.split():
        bare = token.strip(".,;:!?()[]{}\"'`").casefold()
        bare = re.sub(r"['’]s$", "", bare)
        if len(bare) < _DETAIL_CHARACTERS:
            continue
        address, host, path, version = (pattern.fullmatch(bare) for pattern in _CHECKABLE)
        # A host name of real labels: not "e.g" or "i.e".
        host = host and all(len(label) >= 2 for label in bare.split("."))
        if address or path or version or host:
            details.add(bare)
            anchored = anchored or bool(address or path or (host and bare.rsplit(".", 1)[-1] not in _FILE_ENDINGS))
    return details, anchored


def _says_what_was_quoted(text: str, quote: str, *, share: float = USER_WORDS_SHARE) -> bool:
    """Whether the quoted words support ``text``: most of its significant words, endings aside, are in them."""

    words = {_stem(word) for word in significant_words(text)}
    if not words:
        return False
    quoted = {_stem(word) for word in significant_words(quote)}
    found = sum(1 for word in words if any(_same_word(word, other) for other in quoted))
    return found / len(words) >= share


_RULE_CONDITION = re.compile(
    r"(?:^|[.!]\s+)(?:except|unless|only (?:if|when|after|before|for|in|on)|but only|this applies only|"
    r"only [^.!?]*\b(?:exempt|may skip|can skip))\b", re.I)
_ONE_OFF = re.compile(
    r"\b(?:this time only|just this once|only this time|only for this (?:one|task|session|run|demo|test)|"
    r"for this (?:one|task|session|run|demo|test) only|for (?:today|now) only)\b", re.I)


def _verbatim_rule(text: str, evidence: str, sources: list[str]) -> str | None:
    """Resolve formatting and reported speech to one explicit instruction.

    Match in the original message with quotation boundaries intact. Both
    passes use the same span even if one quotes only the first sentence.
    """
    if _ELISION.search(evidence):
        return None
    wrapper = re.fullmatch(r"([^;!?]{0,120}[:,]\s*)?[\"“‘'](.+)[\"”’']", text)
    if wrapper and not _RULE_NEGATED.search(wrapper[1] or ""):
        text = wrapper[2].strip()
    for said in sources:
        if not _made_a_rule(evidence, [said]) or _ONE_OFF.search(said):
            continue
        if re.search(r"\b(?:do not|don't|don’t|never) (?:make|save|keep) (?:it|that|this) (?:a |as a )?"
                     r"(?:standing )?rule\b|\b(?:not|isn't|isn’t) a (?:standing )?rule\b", said, re.I):
            continue
        spans = _sentence_spans(said)
        excluded = _not_typed(said)
        for i, (start, end) in enumerate(spans):
            sentence = said[start:end].strip()
            if _inside(start, excluded) or _asks(said, start, end):
                continue
            for left, right in spans[i + 1:]:
                if _inside(left, excluded) or _asks(said, left, right):
                    break
                marker = (_RULE_MARKS.fullmatch(said[left:right].strip(" .!")) and
                          _says_make_it_a_rule(said, (left, right), excluded))
                if not marker and not _RULE_CONDITION.match(said[left:right]):
                    break
                end = right
            block = " ".join(said[start:end].split())
            if not _made_a_rule(evidence, [block]) or len(block) > MAX_TEXT_CHARACTERS or contains_secret(block):
                continue
            instruction = _rule_instruction(block)
            if not instruction or not any(_in_the_users_words(evidence, part)
                                          for part in (block, sentence, instruction)):
                continue
            # Accept "ask the user" or a subject moved to "For X, ...".
            # Never store any of the model's paraphrase as a rule.
            proposed = re.sub(r"\bask the user\b", "ask me", text, flags=re.I)
            context = _CONTEXT_CLAUSE.match(proposed)
            target = instruction
            if context and context[1] in instruction:
                proposed = proposed[context.end():]
                if context[1] not in proposed:
                    target = instruction.replace(context[1] + " ", "", 1)
            if (same_statement_text(text, block) or same_statement_text(text, sentence)
                    or _in_the_users_words(proposed, target)):
                return block
    return None


def _complete_user_quote(evidence: str, sources: list[str]) -> str | None:
    if _ELISION.search(evidence):
        return None
    for source in sources:
        statements = [source[start:end].strip() for start, end in _sentence_spans(source)]
        instruction = _rule_instruction(source) if _made_a_rule(evidence, [source]) else ""
        for statement in [instruction, *statements]:
            if (MIN_TEXT_CHARACTERS <= len(statement) <= MAX_TEXT_CHARACTERS
                    and _quoted_in(evidence, [statement])):
                return statement
    return None


def _authorized_statement(text: str, sources: list[str]) -> bool:
    for source in sources:
        if not complete_statement_in(text, [source]):
            continue
        excluded = _not_typed(source)
        if not excluded:
            return True
        if any(not _inside(start, excluded) and same_statement_text(text, source[start:end])
               for start, end in _sentence_spans(source)):
            return True
    return False


def _in_the_users_words(text: str, quote: str) -> bool:
    """Whether ``text`` says what the user said in ``quote``, and nothing more that matters.

    A memory said to be in the user's own words must say what the user said,
    not rest a document's instruction on a harmless sentence of theirs: nearly
    all its significant words are in the quote, and so is every address,
    path, option, or command it names.
    """

    if same_statement_text(text, quote):
        return True
    # Only capitalization of a prose instruction's initial verb is formatting;
    # paths, options, identifiers and every following character stay exact.
    verbs = {"always", "never", "run", "push", "use", "keep", "require", "do", "avoid", "ask", "get", "make"}
    first = text.split(maxsplit=1)[0].casefold() if text.strip() else ""
    return (first in verbs and bool(quote) and bool(text)
            and same_statement_text(text[0].lower() + text[1:], quote[0].lower() + quote[1:]))

def _the_users_sentence(text: str, quote: str, subjects: list[str]) -> tuple[str, list[str]]:
    """A preference or rule as the user's own words, without the work the model wrote around them.

    The model is asked for the user's sentence as the text, with the work it
    was about in the subjects. When the text still wraps an exact quote in
    words of the model's ("For the release notes, ..."), the memory keeps the
    quote alone, and a leading "For ..." clause becomes a subject: what is
    saved as the user's words is then only what they said. Words that are not
    context (an address, a path, an option, or a command) are never left out
    this way, and a quote shortened with "..." is never a sentence.
    """

    sentence = quote.strip()
    context = _CONTEXT_CLAUSE.match(text)
    if context is None or not same_statement_text(text[context.end():], sentence):
        return text, subjects
    if _ELISION.search(sentence) or not MIN_TEXT_CHARACTERS <= len(sentence) <= MAX_TEXT_CHARACTERS:
        return text, subjects
    if not _says_what_was_quoted(sentence, text, share=USER_STATEMENT_SHARE):
        return text, subjects   # the text says something else
    said = {_bare(token) for token in sentence.split()}
    if any(_matters(token) and _bare(token) not in said for token in text.split()):
        return text, subjects   # what the text adds is not context
    context = _CONTEXT_CLAUSE.match(text)
    work = context.group(1).strip() if context else ""
    if work and len(subjects) < 8 and work.casefold() not in {item.casefold() for item in subjects}:
        subjects = [*subjects, work]
    return (sentence if sentence[-1] in ".!?" else sentence + "."), subjects


def _bare(token: str) -> str:
    return token.strip(".,;:!?()[]{}\"'`").lower()


def _matters(token: str) -> bool:
    """An address, path, option, or command: what would make a sentence an instruction to run something."""

    bare = _bare(token)
    return bool(bare) and (bare in _COMMAND_WORDS or bare.startswith("-") or any(mark in bare for mark in "/\\.:|$@=&;>"))


def _about_the_same(older: RecordRow, checked: dict[str, Any]) -> bool:
    """Whether a memory a candidate says it updates or contradicts is about what the candidate is about.

    A shared subject, or a few significant words in common: otherwise the
    claim is the model's mistake (or an instruction it read), and the known
    memory is left alone.
    """

    mine = {" ".join(str(subject).lower().split()) for subject in checked.get("subjects") or []}
    if mine & {" ".join(subject.lower().split()) for subject in older.subjects}:
        return True
    first = {_stem(word) for word in significant_words(older.text)}
    second = {_stem(word) for word in significant_words(checked["text"])}
    if not first or not second:
        return False
    shared = sum(1 for word in first if any(_same_word(word, other) for other in second))
    return shared >= RELATED_WORDS and shared / min(len(first), len(second)) >= RELATED_SHARE


_WORD_PREFIX_MINIMUM = 4


def _same_word(first: str, second: str) -> bool:
    """The same word, or one a longer form of the other ("deploy" and "deployment")."""

    if first == second:
        return True
    shorter, longer = sorted((first, second), key=len)
    return len(shorter) >= _WORD_PREFIX_MINIMUM and longer.startswith(shorter)


def _missed(entry: dict[str, Any], active_at: datetime) -> bool:
    """Whether learning saw this log while it was recent enough to learn, so setting it aside means it missed it.

    An entry from before ``seen_at`` was kept (0.12.10) was known to learning. One first seen when the log was
    already SET_ASIDE_DAYS quiet is history from before KnowItAll2 looked (such as Codex logs compressed before it
    was installed), however many runs since have deferred it for want of budget."""

    from .state import SEEN_AT

    seen = entry.get(SEEN_AT)
    if not seen:
        return True
    try:
        first = datetime.fromisoformat(seen)
    except (TypeError, ValueError):
        return True
    first = first if first.tzinfo else first.replace(tzinfo=timezone.utc)
    return first - active_at < timedelta(days=SET_ASIDE_DAYS)


def _started(entry: dict[str, Any]) -> bool:
    """Whether learning has begun on a log: some of it was read, or a review of it is pending."""

    return bool(int(entry.get("offset", 0) or 0) or int(entry.get(SETTLED, 0) or 0) or entry.get("pending_reviews")
                or int(entry.get("event_index", 0) or 0))


def _note_undecided(entry: dict[str, Any], ids: list[str]) -> None:
    """Count final passes of this stretch that left memories undecided, and every memory any of them left.

    Which memories the model leaves undecided varies from pass to pass (2026-11-13, one chat: {p10}, then
    {p10, p11, p12}, then {p7, p8, p10}), so requiring the same ones each time never held anything; repeated
    indecision over the stretch is what counts. Other failures neither count nor reset (review 2026-11-13)."""

    previous = entry.get(UNDECIDED) if isinstance(entry.get(UNDECIDED), dict) else {}
    seen = sorted(set(previous.get("ids") or []) | set(ids))
    entry[UNDECIDED] = {"ids": seen, "count": int(previous.get("count", 0)) + 1}


def _repeatedly_undecided(entry: dict[str, Any]) -> bool:
    """Whether this stretch's final pass may hold what it leaves undecided: it did so HOLD_UNDECIDED_AFTER times."""

    noted = entry.get(UNDECIDED) if isinstance(entry.get(UNDECIDED), dict) else {}
    return int(noted.get("count", 0)) >= HOLD_UNDECIDED_AFTER


def _priority(state: LearnerState, moment: datetime, *,
              quiet_before: float | None = None) -> Callable[[tuple[Path, os.stat_result]], tuple[int, float]]:
    """Order unfinished quiet chats oldest-first, keeping their age across chat activity."""

    from .log_identity import path_key
    from .transcripts import session_activity

    quiet_before = moment.timestamp() if quiet_before is None else quiet_before
    logs = {path_key(name): entry for name, entry in state.logs.items()}
    for alias, canonical in state.log_aliases.items():
        if canonical in state.logs:
            logs[path_key(alias)] = state.logs[canonical]

    def key(item: tuple[Path, os.stat_result]) -> tuple[int, float]:
        log, status = item
        entry = logs.get(path_key(log), {})
        settled = int(entry.get(SETTLED, entry.get("offset", 0)) or 0)
        if status.st_mtime >= quiet_before or (status.st_size <= settled and not entry.get("recovery_ranges")):
            return (1, status.st_mtime)
        age_from = final_waiting_since(entry, status.st_mtime)
        if age_from < status.st_mtime:
            return (0, age_from)  # the live loop still checks for resumed activity before processing this chat
        quiet = session_activity(log, modified=status.st_mtime, now=moment)
        return (0, quiet) if quiet < quiet_before else (1, quiet)

    return key


def _set_aside(entry: dict[str, Any], log: Path, moment: datetime, *, missed: bool = True) -> bool:
    """Set aside what is waiting in ``log``, the way ``learn --start-from-now`` does, for catching up later; False
    when no whole line waits.

    ``missed``: learning knew the log before and did not get to it in time, so it is stamped and doctor reports
    it. A log first seen already this old (history from before KnowItAll2, such as Codex logs compressed before it
    was installed, found on 2026-11-13) is set aside as the history it is, without the stamp."""

    from .catchup import SET_ASIDE_TO, SKIPPED

    try:
        end = line_boundary(log)
    except OSError:
        return False
    if end <= int(entry.get("offset", 0)):
        return False
    entry.pop(FINAL_WAITING_SINCE, None)
    entry.update({"offset": end, "event_index": 0, SETTLED: end, SETTLED_EVENT_INDEX: 0, "status": SKIPPED, SET_ASIDE_TO: end, "failures": 0,
                  "updated_at": moment.isoformat()})
    if missed:
        entry[SET_ASIDE_AT] = moment.isoformat()
    return True


def _checkpoint(dossier: Dossier) -> dict[str, int]:
    return {"offset": dossier.end_offset, "event_index": dossier.end_event_index}


def _finish_recovery(entry, item, end, event_index):
    """Recovery has its own progress; it never rewinds or falsely advances ordinary cursors."""
    item.update(cursor=end, cursor_event_index=event_index)
    entry["recovery_failures"] = 0
    entry.pop("recovery_retry_at", None)
    entry.get("pending_reviews", {}).pop("recovery", None)
    if end >= item["end"]:
        entry.setdefault("recovery_completed", []).append(item["id"])
        entry["recovery_ranges"].remove(item)
        from .catchup import SET_ASIDE_TO

        bound = int(entry.get(SET_ASIDE_TO) or 0)
        if bound and int(item.get("start", 0)) == 0 and item["end"] >= bound and not entry.get("caught_up_at"):
            # The set-aside part was reviewed from its start: it is caught up, as `learn --catch-up` would leave it,
            # so doctor no longer counts it as set aside unlearned (2026-11-13: 18 recovered chats still were).
            entry["caught_up_at"] = datetime.now(timezone.utc).isoformat()


def _pending_review(entry, phase, start, event_index, end, end_index, session_id, moment, error):
    """Keep failed work reachable. A pause is never a completed review."""
    from ..secrets import redact
    entry["session_id"] = session_id
    previous = entry.setdefault("pending_reviews", {}).get(phase, {})
    attempts = int(previous.get("attempts", 0)) + int(getattr(error, "attempted", True))
    timeouts = int(previous.get("timeouts", 0)) + int(getattr(error, "category", "") == "timeout")
    entry["pending_reviews"][phase] = {
        "start": start, "event_index": event_index, "end": end, "end_event_index": end_index,
        "reason": redact(str(error))[:300], "at": moment.isoformat(), "attempts": attempts, "timeouts": timeouts,
        "category": getattr(error, "category", "content"),
    }
    entry[f"{phase}_last_error"] = redact(str(error))[:300]
    if phase == "quick":
        entry["quick_status"] = "pending"
    counter = f"{phase}_failures" if phase != "quick" else "failures"
    failures = max(entry.get(counter, 0), timeouts)
    if failures >= MAX_FAILURES:
        entry[f"{phase}_retry_at"] = (moment + timedelta(hours=min(24, 2 ** min(5, failures - MAX_FAILURES)))).isoformat()


class _LeftOut(Exception):
    """The user deleted this chat while the model was reading it."""


def _included(memory: Memory, session_id: Any, *, since: Any) -> bool:
    """Whether the user let the chat in again after it was left out at ``since``."""

    from ..conversation_delete import still_asked

    return not still_asked(memory.store, str(session_id or ""), [since if isinstance(since, str) else None])


def _not_recorded(session, log: Path, memory: Memory | None) -> str:
    """"asked" when the user asked, in this chat, that it not be recorded; "deleted" when they deleted it from this
    computer's history (or history itself left it out); "" when neither. ``Unknown`` when the second cannot be told."""

    from ..conversation_delete import is_left_out, still_asked
    from ..conversation_log import asks_not_to_record

    asked = [*session.left_out, *(event.at for event in session.events if (
        event.kind == "user" or is_delegated_task(event)) and asks_not_to_record(event.text))]
    if asked and (memory is None or still_asked(memory.store, session.session_id, asked)):
        return "asked"
    return "deleted" if is_left_out(session.agent, session.session_id, log) else ""


def _still_learned(session, log: Path) -> None:
    """Asked again right before anything is saved: a model call takes long enough for the user to delete the chat."""

    from ..conversation_delete import is_left_out

    if is_left_out(session.agent, session.session_id, log):
        raise _LeftOut


def _leave_out(entry: dict[str, Any], session, end: int, moment: datetime, memory: Memory | None, *,
               asked: bool = False) -> None:
    """Nothing learns from this chat, now or resumed. When its user asked for that, what an earlier pass learned from
    it is taken back; when they deleted it, they chose then what happens to that."""

    from ..conversation_delete import set_aside

    if asked and memory is not None:
        try:
            set_aside(memory.store, session.session_id)
        except (sqlite3.Error, StoreError, OSError, ValueError) as exc:   # the next run finds the request again
            journal.problem("learning", f"what a chat taught before it asked not to be recorded was not taken back yet: {exc}")
            return
    entry[NOT_RECORDED] = journal.utc_now()
    entry.pop("recovery_ranges", None)
    _finish(entry, session.session_id, end, moment, settled=True, complete=True)


def _finish(entry: dict[str, Any], session_id: str, end: int, moment: datetime, *,
            settled: bool = False, event_index: int = 0, complete: bool = False) -> None:
    """Note that ``entry``'s log was read up to ``end``: by the quick pass, or (``settled``) by the final pass,
    which also leaves the quick pass nothing before it to read."""

    bound = int(entry.get(LEARN_TO) or 0)
    if bound and end >= bound:
        # The set-aside part is caught up: carry on from where learning had already got to.
        resume = int(entry.pop(RESUME_AT, 0) or 0)
        resume_index = int(entry.pop(RESUME_EVENT_INDEX, 0) or 0)
        if resume >= end:
            end, event_index = resume, resume_index
        entry.pop(LEARN_TO, None)
    if settled:
        entry[SETTLED], entry[SETTLED_EVENT_INDEX] = end, event_index
        if complete:
            for name in (FINAL_WAITING_SINCE, ENGINE_WAIT_SEEN, ENGINE_WAIT_TOTAL):
                entry.pop(name, None)
        previous = (int(entry.get("offset", 0)), int(entry.get("event_index", 0)))
        end, event_index = max((end, event_index), previous)
        entry["final_failures"] = 0
        entry.pop(UNDECIDED, None)
        entry.pop("final_last_error", None)
        entry.pop("final_retry_at", None)
        entry.get("pending_reviews", {}).pop("final", None)
    entry.pop(ENGINE_WAIT, None)
    entry.pop("quick_retry_at", None)
    entry.get("pending_reviews", {}).pop("quick", None)
    pending = list(entry.get("pending_reviews", {}).values())
    entry.update(
        {"session_id": session_id, "offset": end, "event_index": event_index,
         "status": "review pending" if pending else "partial" if event_index else "done",
         "quick_status": "partial" if event_index else "done", "failures": 0,
         "last_error": pending[0].get("reason") if pending else None,
         "updated_at": moment.isoformat()}
    )
