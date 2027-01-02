"""Remember, recall, forget, and brief: the operations every interface shares."""

from __future__ import annotations

import hashlib
import math
import re
import time
import unicodedata
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, replace as _replace_fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from . import journal
from .identity import ProjectIdentity, identify, path_project_id
from .quotes import quoted_in
from .secrets import find_secrets, redact
from .quotes import same_statement_text
from .store import RecordRow, Store

KINDS = ("fact", "procedure", "decision", "lesson", "rule", "note")
SOURCES = ("user", "observed", "inferred")
SCOPES = ("global", "project")
RECALL_SCOPES = ("all", "project", "global", "everywhere")
RELATED_RECALL_LIMIT = 2
RELATED_RECALL_MATCH_LIMIT = 5
_DEVICE_IDENTIFIER = re.compile(r"(?i)\b(?=[a-z0-9-]{5,40}\b)(?=[a-z0-9-]*[0-9])[a-z][a-z0-9]*(?:-[a-z0-9]+)*\b")

MAX_TEXT_CHARACTERS = 2000
MAX_LABELS = 8
MAX_LABEL_CHARACTERS = 80
DEFAULT_RECALL_LIMIT = 8
MAX_RECALL_LIMIT = 25
DEFAULT_BRIEFING_CHARACTERS = 3600
BRIEFING_ITEM_CHARACTERS = 240
BRIEFING_RULE_CHARACTERS = 200
# Three lines of tool rules (study of 2026-10-13: three answered 13 of 33 held quirk moments, all before the first
# try, at three lines a chat; five answered 15 at five).
BRIEFING_TOOL_RULES = 3
BRIEFING_TOOL_RULE_CHARACTERS = 260
# For a chat that moves to another project: that project's part of a briefing.
CONTENTS_CHARACTERS = 1800
# The briefing shows the project's most useful memories in full, then a table
# of contents: the headlines of the rest, by system, most useful first.
KEY_POINTS = 3
# The briefing also gives in full the project's newest memories from this many hours, up to this many.
LATEST_HOURS = 72
LATEST_SHOWN = 2
# A shared rule with this tag is in every project's briefing, whatever system it is filed under.
EVERYWHERE_TAG = "everywhere"
HEADLINE_CHARACTERS = 90
CONTENTS_HEADER = "Also known here (recall with a few of these words for the details):"
MOVED_HEADER = ("KnowItAll2 knows this about project {name}, where this chat is now working "
                "(recall with a few of these words for the details):")
# Most useful first: how to do things and reach systems, then decisions and
# lessons, then descriptions. Current-state notes ("status") go out of date,
# so briefings leave them out; recall still finds them.
_FACET_ORDER = ("howto", "access", "signin", "where", "decision", "lesson", "can_do", "rule", "about", "other")
_KIND_FACETS = {"procedure": "howto", "decision": "decision", "lesson": "lesson", "rule": "rule", "fact": "about",
                "note": "other"}
# A user rule counts as already in a project's instructions when one section of
# the project's AGENTS.md or CLAUDE.md contains its own words, in order (letters
# and digits alone, so wrapping and formatting do not matter): a section that only
# shares most of its words may say the opposite. Short rules always show.
_INSTRUCTED_MINIMUM_WORDS = 8
_INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md")
_INSTRUCTION_FILE_LIMIT = 256 * 1024
FRESH_DAYS = 90
FRESHNESS_FLOOR = 0.6
# A question the background review has not settled within this time goes to the user.
QUESTION_REVIEW_DAYS = 3
# And one handed to agents that none checked within this time after that.
QUESTION_CHECK_DAYS = 7
TASK_OFFER_HEADER = (
    "KnowItAll2 asks (optional; only if it is quick and look-only, and never in the way of the user's task):"
)

VERIFICATION_FOR_SOURCE = {"user": "user_stated", "observed": "observed", "inferred": "unverified"}
VERIFICATION_STRENGTH = {"unverified": 0, "observed": 1, "user_stated": 2}
# What is true about a system, as opposed to what the user wants (rules, preferences, decisions).
FACT_KINDS = frozenset({"fact", "procedure", "lesson"})
# How the user wants things done, said in a chat: a note with this tag, weighed like any memory. Said in this many
# chats, it is a lasting preference that briefings show (the user, 2026-10-11).
PREFERENCE_TAG = "preference"
# What the quick pass learned while its chat was still going on: shown at once, labelled, until the final pass
# confirms, corrects, or retires it (the user, 2026-10-13).
PROVISIONAL_TAG = "provisional"
# The weaker side of a disagreement still being checked: shown with a warning and ranked lower, until it is
# settled (by an agent's check, the user, or after a week by the evidence).
DISPUTED_TAG = "disputed"
# A tool rule's tag (``commands.RULE_TAG``): only the rule writer sets it (``tool_rules.save_rule``). One remember
# call with it made a rule every chat was given first (review 2026-10-14, E-H1). A rule's other tags (``shell:``,
# ``error:``, ...) grant nothing without it and the writer's name, so they stay ordinary words (review b, F-L6).
RESERVED_TAGS = frozenset({PROVISIONAL_TAG, DISPUTED_TAG, "tool-rule"})
LASTING_PREFERENCE_CHATS = 3
BRIEFING_PREFERENCES = 10
# The reason on the user's words said again, replaced by the memory that holds the preference (``Store.times_said``).
SAID_AGAIN = "said again by the user; counted on"
# Two statements are the same one said again when this share of their distinct words is shared.
SAME_STATEMENT_SHARE = 0.9
DEFAULT_HISTORY_LIMIT = 20
_VERIFICATION_BOOST = (1.0, 1.05, 1.15)
_STOPWORDS = frozenset(
    "a about an and any anything are as at be been but by can could did do does for from had has have "
    "how i if in is it its know me my of on or our should so tell that the their them then there these "
    "this those to us was we were what when where which who why will with would you your".split()
)
# Split like SQLite's unicode61 tokenizer: anything but letters and digits,
# including underscores, separates tokens.
_TERM_SPLIT = re.compile(r"[\W_]+")
_HASH_LIKE = re.compile(r"[0-9a-f]{12,}")
# Tool-call serialization leaking into a text argument (seen in live use).
_TOOL_CALL_MARKUP = re.compile(r"</text>|</?parameter\b|</?invoke\b|</?function_calls\b")
# Recall ranks memories by the share of the query they cover, each keyword
# weighted by how rare it is. A memory covering at least half is a match; one
# covering less, down to the partial share, is shown as a partial match when
# there are few matches, so a long, specific query still finds what is there,
# while a memory that shares one common word with the query is not shown.
STRONG_MATCH_SHARE = 0.5
PARTIAL_MATCH_SHARE = 0.3
_ABSOLUTE_PATH = re.compile(r"""(?:^|[\s"'=(`])(?:[A-Za-z]:[\\/]|\\\\[^\\\s]+\\|/[\w.-]+/)[\w.-]""")
PARTIAL_MATCHES_SHOWN = 3
# A search that names a catalogued service, server, device or software, by its name or an alias, also shows up to
# this many of the memories filed under it as how to reach it or where its sign-in is kept, below what matched. An agent that guessed the method ("nas1 ... credentials SMB access") was shown four memories about NFS,
# and the six that said how to reach the NAS were ranked out (2026-10-04). Adding them below, rather than
# reordering the results, hides nothing the search showed before.
WAYS_IN_SHOWN = 6
# Each named system's ways in are added only until the whole answer shows this many of them.
WAYS_IN_PER_SYSTEM = 3
_WAYS_IN_FACETS = ("access", "signin")
_INFRASTRUCTURE_KINDS = ("service", "server", "device", "software")
# Word endings recall ignores, so "releases" finds "release" and "deployed" finds "deploy".
_ENDINGS = ("ing", "ed", "es", "s")
_STEM_MINIMUM = 4


class MemoryInputError(ValueError):
    """A request the caller can fix; the message explains how."""


class CorrectionDropsDetails(MemoryInputError):
    """A correction (``remember`` with ``replaces``) that would drop details of the memory it replaces besides the
    one it corrects. Nothing was saved; the message tells the agent how to correct it instead."""

    def __init__(self, older: RecordRow, dropped: Sequence[str], *, quoted: bool = False) -> None:
        self.older, self.dropped = older, list(dropped)
        where = "outside the words quoted in 'wrong'" if quoted else "besides one corrected detail"
        super().__init__(
            f"Not saved: this would replace [{older.id}] but also drops or changes words of it {where} "
            f"({', '.join(dropped)}). [{older.id}] says: \"{_shorten(older.text, 300)}\" A correction keeps what "
            f"it does not correct. The simplest way: use correct with id {older.id}, each wrong passage as old and what "
            "takes its place as new; everything else then stays by itself. Or use remember again with "
            f"replaces={older.id}, the whole corrected memory as text, and wrong set to all the exact words of "
            f"[{older.id}] that are wrong or outdated (several passages with ... between them, or all of it): those may "
            "change, and everything else must stay. Do not save the correction "
            "beside it with distinct=true: the wrong memory would stay active. distinct=true is only for a "
            "separate fact."
        )


@dataclass(frozen=True)
class RememberResult:
    status: str
    record: RecordRow
    replaced: RecordRow | None = None
    # The memory it was meant to replace, kept because its evidence is stronger; a question asks which is right.
    kept: RecordRow | None = None

    def describe(self) -> str:
        if self.status == "already_known":
            text = f"Already known as [{self.record.id}]; marked as confirmed."
        else:
            text = f"Saved [{self.record.id}] ({self.record.kind}, {_scope_label(self.record, None)})."
        if self.replaced is not None:
            text += f" It replaces [{self.replaced.id}]."
        if self.kept is not None and is_users_choice(self.kept):
            text += (f" [{self.kept.id}] is what the user wants, in their own words, so it was not replaced: both "
                     "are kept, and the user will be asked which is right.")
        elif self.kept is not None and in_users_words(self.kept):
            text += (f" [{self.kept.id}] is what the user decided or required, in their own words, so it was not "
                     "replaced: both are kept until KnowItAll2 finds out which is right.")
        elif self.kept is not None and self.kept.verification == "user_stated":
            text += (f" [{self.kept.id}] is the user's own statement, and only something observed corrects it: "
                     "both are kept until KnowItAll2 finds out which is right.")
        elif self.kept is not None:
            text += (f" [{self.kept.id}] is better verified ({self.kept.verification}), so it was not replaced: "
                     "both are kept until KnowItAll2 finds out which is right.")
        return text


@dataclass(frozen=True)
class Rejoined:
    """What ``Memory.rejoin`` filed, or would file, under a project from before its repository had a remote."""

    project: ProjectIdentity
    old_id: str
    record_ids: tuple[str, ...]
    active: int
    duplicates: int  # active memories the project already had; kept as replaced by those
    inactive: int  # retired and replaced memories, moved along so a restore brings them back here

    def describe(self, *, dry_run: bool = False) -> str:
        verb = "Would file" if dry_run else "Filed"
        parts = [f"{self.active} {'memory' if self.active == 1 else 'memories'}"]
        if self.duplicates:
            parts.append(f"{self.duplicates} of them already known there, kept as replaced")
        if self.inactive:
            parts.append(f"{self.inactive} retired or replaced")
        return (f"{verb} what was saved in {self.project.root} before its repository had a remote under project "
                f"{self.project.name}: {', '.join(parts)}.")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_users_choice(record: RecordRow) -> bool:
    """Whether ``record`` is the user's own choice, in their own words: one of their rules, or a note of how they
    like to work (a preference).

    Only the user's own words change those, and only the user settles a conflict with them. What the user said
    about how a project or system works (a decision, a requirement, a fact) is project information: trusted, but
    not the user's personal choice, so an observation may question it (the user, 2026-10-13: "most of these are
    simply project information").
    """

    return record.verification == "user_stated" and record.kind in ("rule", "note")


def in_users_words(record: RecordRow) -> bool:
    """Whether ``record`` is something the user stated that is not a plain fact about a system: their rules and
    preferences, and what they decided or required for a project. An agent does not retire it unasked."""

    return record.verification == "user_stated" and record.kind not in FACT_KINDS


def confirmation_after(record: RecordRow, evidence: str | None, at: str | None, *, same_evidence: bool = False,
                       raise_label: bool = True) -> tuple[str, str | None]:
    """The label ``record`` has after new evidence of strength ``evidence`` given at ``at``, and the date of the
    evidence that label stands on (``confirmed_at``), which freshness, recency and status expiry read (F3).

    The date is when the evidence was given, not when it reached the store: a chat learned late, an import.
    Evidence at least as strong as the label confirms it: stronger raises the label (unless ``raise_label`` is
    off) and dates it ``at``, even before the date it had; as strong moves the date forward to ``at``, never
    back, so the same evidence given again moves nothing. Weaker evidence, none (``evidence`` None), or
    ``same_evidence`` (the same chat saying it again, for a caller that cannot date its evidence) leaves the
    date; the same chat may still raise the label. Evidence of unknown time (``at`` None) changes nothing: a
    label is never put on a date that belongs to other evidence, and unknown stays unknown.
    """

    if evidence is None or at is None:
        return record.verification, record.confirmed_at
    gained = VERIFICATION_STRENGTH[evidence] - VERIFICATION_STRENGTH[record.verification]
    if gained > 0 and raise_label:
        return evidence, at
    if gained < 0 or same_evidence:
        return record.verification, record.confirmed_at
    # Any known date is later than an unknown one (an undated import keeps no confirmation date).
    held = record.confirmed_at
    return record.verification, (at if held is None or at > held else held)


def may_supersede(older: str, newer: str, *, older_kind: str | None = None) -> bool:
    """Whether evidence of verification ``newer`` may replace a memory of verification ``older``.

    Evidence must be at least as strong. The user's own statement gives way to
    the user's own words, and, when it says what is true about a system
    (``older_kind`` a fact, procedure, or lesson), to what an agent observed.
    """

    if older == "user_stated":
        return newer == "user_stated" or (newer == "observed" and older_kind in FACT_KINDS)
    return VERIFICATION_STRENGTH[newer] >= VERIFICATION_STRENGTH[older]


def may_replace_unasked(older: RecordRow, *, kind: str, text: str, verification: str) -> bool:
    """Whether learning or maintenance may replace ``older`` with a memory of this kind, text, and verification.

    Evidence must be at least as strong. Newer words of the user win over older
    ones without asking: what the user said once is context, not law (the
    user, 2026-10-11). A rule gives way only to a newer rule, or to the same
    rule said again.
    """

    if not may_supersede(older.verification, verification, older_kind=older.kind):
        return False
    return older.kind != "rule" or kind == "rule" or same_statement(older, kind=kind, text=text)


def replacement_refusal(older: RecordRow, newer: RecordRow, *, verification: str | None = None) -> str | None:
    """Why an agent lacks authority to replace a memory, independently of what the edit would retain."""
    if may_replace_unasked(older, kind=newer.kind, text=newer.text, verification=verification or newer.verification):
        return None
    return "the user's own words" if in_users_words(older) else "weaker evidence"


def same_statement(record: RecordRow, *, kind: str, text: str) -> bool:
    """Whether ``kind`` and ``text`` say what ``record`` says, in nearly the same words.

    The same kind, and the same letters and digits or nearly all the same words.
    """

    if record.kind != kind:
        return False
    if same_statement_text(record.text, text):
        return True
    # Prose punctuation is formatting; technical tokens retain their exact spelling.
    technical = re.compile(r"[\\/=@$`\"]|--|\w[.:]\w|[0-9]")
    if technical.search(record.text) or technical.search(text):
        return False
    return re.findall(r"\w+|[^\w\s.,;:-]", record.text) == re.findall(r"\w+|[^\w\s.,;:-]", text)


class Memory:
    """The memory operations, bound to one store and one calling agent.

    Each operation is recorded in the activity journal. The learner turns that
    off for its saves, because it records every candidate with more detail.
    """

    def __init__(
        self, store: Store, *, agent: str | None = None, clock: Callable[[], str] = utc_now,
        record_events: bool = True,
    ) -> None:
        self.store = store
        self.agent = agent
        self._clock = clock
        self._record_events = record_events
        self._touched: set[tuple[str, str]] = set()

    def now(self) -> str:
        return self._clock()

    # While a briefing is built on a store opened only to read (the session-start hook): the writes it would
    # make, as (whether the write runs its own transactions, the write), for ``make_writes``.
    _later: list[tuple[bool, Callable[[], object]]] | None = None
    # The requests such a briefing holds, as (its lines, the tasks), until ``make_writes`` has counted them.
    _uncounted: list[tuple[str, list[dict[str, Any]]]] = []

    def put_off_writes(self) -> None:
        """Keep the writes that reading would make (the project's last use, a briefing's record of use, and
        the questions and requests it offered) for :meth:`make_writes`, so a store opened only to read will do.
        The briefing then goes through :meth:`only_counted`."""

        self._later, self._uncounted = [], []

    def make_writes(self, store: Store) -> None:
        """Make the writes put off, on ``store``: in one transaction, which raises when the store stays busy
        past its timeout, and then none are made; after it, a project's rejoining, which takes its own."""

        later, self._later = self._later or [], None
        self.store = store
        with store.transaction():
            for alone, write in later:
                if not alone:
                    write()
            now = self._clock()
            uncounted = [(lines, tasks) for lines, tasks in self._uncounted
                         if not all([store.offer_task(task, now=now) for task in tasks])]
        self._uncounted = uncounted   # only now is it certain that the others were counted
        for alone, write in later:
            if alone:
                write()

    def only_counted(self, text: str) -> str:
        """A briefing without the requests that were not counted as shown: the store stayed busy, or another chat
        was shown the request, or it was settled, since the briefing was read."""

        for lines, _tasks in self._uncounted:
            text = text.replace("\n" + lines, "", 1)
        return text

    def _write(self, write: Callable[[], object], *, alone: bool = False) -> None:
        if self._later is None:
            write()
        else:
            self._later.append((alone, write))

    def project_for(self, project_path: str | Path | None) -> ProjectIdentity | None:
        identity = identify(Path(project_path) if project_path else Path.cwd())
        if identity is not None and (identity.id, identity.path_key) not in self._touched:
            now = self._clock()
            self._write(lambda: self.store.touch_project(identity, now))
            self._touched.add((identity.id, identity.path_key))
            self._write(lambda: self._rejoin_quietly(identity), alone=True)
        return identity

    def _rejoin_quietly(self, identity: ProjectIdentity) -> None:
        try:
            # Not inside another change (an import), which would keep half of it if this one failed.
            if not self.store.connection.in_transaction:
                self.rejoin(identity)
        except Exception as exc:  # never in the way of the work that asked for the project
            journal.problem("project", f"what was saved before {identity.name} had a remote was not "
                                       f"rejoined: {type(exc).__name__}: {exc}")

    def remember(
        self,
        text: str,
        *,
        kind: str = "fact",
        subjects: Iterable[str] = (),
        tags: Iterable[str] = (),
        scope: str | None = None,
        source: str = "inferred",
        replaces: str | None = None,
        wrong: str | None = None,
        project_path: str | Path | None = None,
        session: str | None = None,
        project: ProjectIdentity | None = None,
        recorded_at: str | None = None,
        detect_project: bool = True,
        touch_existing: bool = True,
        reserved_tags: Iterable[str] = (),
        evidence_at: str | None = None,
        undated: bool = False,
    ) -> RememberResult:
        """Save one memory. ``project`` and ``recorded_at`` let an import keep a
        memory's original project and date; ``detect_project`` off leaves the
        current folder's project out of it (the app has no workspace).

        ``evidence_at`` is when the evidence was given (the chat a memory was
        learned from), by default ``recorded_at`` or now; ``undated`` says its
        time is unknown (an import without a date). A new memory's confirmation
        is dated by it; a memory already known is confirmed only by evidence as
        strong as its label, and dated by it (``confirmation_after``, F3).

        ``replaces`` supersedes that memory only when the new evidence is at
        least as strong, and the user's own statement only for the user's own
        words; otherwise both are kept and a question asks which is right.
        ``touch_existing`` off leaves a memory already holding the same words as
        it is, for a save that may still be taken back (the quick pass).

        ``wrong`` goes with ``replaces``: the exact words of the replaced memory that are wrong (a phrase, a
        sentence, or all of it). Inside them anything may change; outside them the correction keeps every
        detail, as any correction must. Without it, a correction may change only one detail, so a wrong claim
        longer than that could not be corrected at all, and agents saved the correction beside the wrong
        memory, which stayed active and kept coming first (a real chat, 2026-12-15).
        """

        _require_choice(kind, KINDS, "kind")
        _require_choice(source, SOURCES, "source")
        if scope is not None:
            _require_choice(scope, SCOPES, "scope")
        wrong = " ".join((wrong or "").split()) or None
        if wrong is not None and not (replaces or "").strip():
            raise MemoryInputError("Not saved: 'wrong' quotes the memory this one corrects; name it in replaces.")
        body = _checked_body(text)
        subject_list = _clean_labels(subjects, "subjects")
        # "provisional" and "disputed" are set by the learner and the questions alone, and the tool rule's tag by the
        # rule writer alone: never through remember. ``reserved_tags`` is the rule writer's way (and a correction
        # of a rule), so a rule is written with its tags in one insert (review b, F-L5).
        tag_list = [tag for tag in _clean_labels(tags, "tags") if tag.casefold() not in RESERVED_TAGS]
        tag_list = [*(tag for tag in _clean_labels(reserved_tags, "tags") if tag not in tag_list), *tag_list]
        if len(tag_list) > MAX_LABELS:
            raise MemoryInputError(f"Use at most {MAX_LABELS} tags.")
        _refuse_secrets(body, subject_list, tag_list)
        if kind == "rule" and source != "user":
            raise MemoryInputError(
                "Not saved: rules must come from the user's own words. If these are the user's own words, "
                "pass --source user (source 'user' in the remember tool); otherwise save it as a fact or note, "
                "or ask the user to confirm it as a rule."
            )
        if project is None:
            project = self.project_for(project_path) if detect_project else None
        else:
            self.store.ensure_project(project, self._clock())
        # What the user decided, or how they want something done, belongs to the project it was said in: said in
        # one project's work, it must not become a rule for every project (the user, 2026-12-15: "if at one I say
        # something like 'no, I dont want to use php for this', that all of a sudden becomes a blanket ban on php
        # anywhere"). Only a rule, which the user's own words make one, is for everywhere by default.
        in_its_project = kind == "decision" or any(tag.casefold() == PREFERENCE_TAG for tag in tag_list)
        effective_scope = scope or ("project" if in_its_project and project is not None else "global")
        if effective_scope == "project" and project is None:
            raise MemoryInputError(
                "Not saved: no project was found for this folder. Use scope 'global', "
                "or pass project_path for a folder inside a Git repository."
            )
        project_id = project.id if effective_scope == "project" and project is not None else None
        verification = VERIFICATION_FOR_SOURCE[source]
        content_hash = _content_hash(body, effective_scope, project_id)
        now = self._clock()
        if evidence_at is not None:
            evidence_at = evidence_time(evidence_at, now)
            undated = undated or evidence_at is None   # not a time: unknown
        with self.store.transaction():
            existing = self.store.find_active_duplicate(content_hash, text=body)
            if existing is not None and not touch_existing:
                return RememberResult("already_known", existing, None, None)
            if existing is not None:
                stronger = max(existing.verification, verification, key=VERIFICATION_STRENGTH.__getitem__)
                # Replacing another memory with what is already known: the known memory takes its place, judged
                # by the evidence it now has, not the caller's alone (review 2026-10-24, F-03).
                replaced, kept = self._to_replace(replaces, stronger, keeping=existing.id)
                self._refuse_dropping(replaced, existing, verification=stronger, source=source, wrong=wrong)
                promoted = kind == "rule" and source == "user" and existing.kind != "rule"
                if promoted:
                    # The user's rule, dated when the user said it, or unknown when undated (F3).
                    self.store.promote_to_rule(existing.id, agent=self.agent, now=now,
                                               confirmed_at=None if undated else (evidence_at or recorded_at or now))
                # Said again: a confirmation only when this evidence is as strong as the label it keeps, dated
                # when it was given (F3). A caller that cannot date its evidence (a live save, dated now) does not
                # confirm by the same chat saying it again. The journal below still notes the mention.
                dated = evidence_at is not None or recorded_at is not None
                held, confirmed = confirmation_after(
                    self.store.get(existing.id) or existing, verification,
                    None if undated else (evidence_at or recorded_at or now),
                    same_evidence=not dated and session is not None and session == existing.source_session)
                self.store.set_confirmation(existing.id, verification=held, confirmed_at=confirmed, now=now)
                have = {tag.casefold() for tag in existing.tags}
                added = [tag for tag in tag_list if tag.casefold() not in have]
                # Saying it again with new tags adds them; only the user's own words change a rule.
                if added and (existing.kind != "rule" or source == "user"):
                    self.store.set_tags(existing.id, [*existing.tags, *added], now=now)
                if replaced is not None and self.supersede_checked(
                        replaced.id, existing.id, actor="user" if source == "user" else "agent",
                        operation="replace", disputed=wrong, reason=_wrong_reason(wrong)) != self.ALLOWED:
                    replaced, kept = None, replaced
                known = RememberResult("promoted" if promoted else "already_known",
                                       self.store.get(existing.id) or existing, replaced, kept)
                # The journal notes the project the agent worked in, even for a global memory.
                self.record_event(
                    "remember", body, outcome="updated" if replaced else "already known",
                    project_id=project.id if project else None,
                    record_ids=[existing.id, *([replaced.id] if replaced else [])],
                    details={"kind": kind, "source": source},
                )
                if kept is not None:
                    from . import review

                    review.ask_conflict(self, kept, known.record)
                return known
            if recorded_at is not None:
                now = recorded_at
            replaced, kept = self._to_replace(replaces, verification)
            if replaced is not None:
                self._refuse_dropping(replaced, _replace_fields(replaced, kind=kind, text=body),
                                      verification=verification, source=source, wrong=wrong)
            record_id = self._new_id()
            self.store.insert_record(
                record_id=record_id,
                kind=kind,
                text=body,
                subjects=subject_list,
                tags=tag_list,
                scope=effective_scope,
                project_id=project_id,
                verification=verification,
                source_kind="user" if source == "user" else "agent",
                source_agent=self.agent,
                source_session=session,
                content_hash=content_hash,
                now=now,
                # Its evidence's own time when known (a chat learned late), else when it was saved; none when it
                # is unknown (an undated import), so that a copy of it never counts as a later confirmation (F3).
                confirmed_at=None if undated else evidence_at, undated=undated,
            )
            if replaced is not None and self.supersede_checked(
                    replaced.id, record_id, actor="user" if source == "user" else "agent",
                    operation="replace", disputed=wrong, reason=_wrong_reason(wrong)) != self.ALLOWED:
                replaced, kept = None, replaced   # a rule gives way only to a rule: kept, and asked
            self.record_event(
                "remember", body, outcome="updated" if replaced else "saved", project_id=project.id if project else None,
                session=session, record_ids=[record_id, replaced.id if replaced else ""],
                details={"kind": kind, "scope": effective_scope, "source": source,
                         **({"wrong": wrong} if wrong and replaced else {})},
            )
            record = self.store.get(record_id)
            assert record is not None
            if kept is not None:
                from . import review

                review.ask_conflict(self, kept, record)
        return RememberResult("saved", record, replaced, kept)

    def _refuse_dropping(self, replaced: RecordRow | None, newer: RecordRow, *, verification: str,
                         source: str, wrong: str | None = None) -> None:
        """Refuse, before anything is written, an agent's correction the gate would refuse for dropping details of
        ``replaced`` besides the one it corrects (``may_supersede_checked``). The agent can say the whole memory
        again; saving the part beside it would leave the two disagreeing.
        Refused for other reasons (the user's own words), it goes on: both are kept and the user is asked.
        ``wrong``, the agent's quote of what is wrong, must be words of ``replaced``: a quote not found there
        would not say which part is wrong."""

        from .learning.maintenance import quoted_passages

        if replaced is None:
            return
        if wrong is not None and not quoted_passages(replaced.text, wrong):
            raise MemoryInputError(
                f"Not saved: 'wrong' must quote words of [{replaced.id}] exactly; these are not in it. Quote several "
                "wrong passages one after the other with ... between them. "
                f"[{replaced.id}] says: \"{_shorten(replaced.text, 300)}\"")
        if source == "user":
            return
        _, why = self.may_supersede_checked(replaced, newer, actor="agent", operation="replace",
                                            verification=verification, disputed=wrong)
        if why == self.DROPS_DETAILS:
            raise CorrectionDropsDetails(replaced, self.correction_drops(replaced, newer.text, disputed=wrong),
                                         quoted=wrong is not None)

    def _to_replace(
        self, replaces: str | None, verification: str, *, keeping: str | None = None,
    ) -> tuple[RecordRow | None, RecordRow | None]:
        """The memory ``replaces`` names, as (replaced, kept): kept when this evidence is too weak to replace it.

        Nothing when ``replaces`` is empty or names ``keeping``, the memory that would take its place, or one
        ``keeping`` already replaced (the same call made again).
        """

        identifier = (replaces or "").strip().strip("[]")
        if not identifier or identifier == keeping:
            return None, None
        found = self.store.get(identifier)
        if found is not None and keeping is not None and found.superseded_by == keeping:
            return None, None
        if found is None:
            raise MemoryInputError(f"Not saved: there is no memory [{replaces}] to replace.")
        if found.status != "active":
            raise MemoryInputError(f"Not saved: [{found.id}] is already {found.status}.")
        if not may_supersede(found.verification, verification, older_kind=found.kind):
            return None, found
        return found, None

    def recall(
        self,
        query: str,
        *,
        limit: int | None = None,
        scope: str = "all",
        project_path: str | Path | None = None,
    ) -> str:
        started = time.perf_counter()
        _require_choice(scope, RECALL_SCOPES, "scope")
        count = DEFAULT_RECALL_LIMIT if limit is None else limit
        if not 1 <= count <= MAX_RECALL_LIMIT:
            raise MemoryInputError(f"limit must be between 1 and {MAX_RECALL_LIMIT}.")
        cleaned = " ".join(str(query or "").split())
        # Headline/pointer context hands agents stable memory IDs. They are
        # references, not words in the full-text index. Honor scope and status.
        references = list(dict.fromkeys(re.findall(r"\bk-[0-9a-f]{10}\b", cleaned)))
        if references:
            project = self.project_for(project_path)
            project_id = project.id if project else None
            if scope == "project" and project is None:
                raise MemoryInputError("No project was found for this folder, so there is nothing project-scoped to search.")
            def allowed(row: RecordRow) -> bool:
                return (scope == "everywhere" or
                        scope == "global" and row.scope == "global" or
                        scope == "project" and row.project_id == project_id or
                        scope == "all" and (row.scope == "global" or row.project_id == project_id))

            # An id an older briefing, file or note still holds may be of a memory since replaced: it leads to
            # what stands in its place. The scope holds for the id asked for and
            # for what is shown; a memory retired with nothing in its place (forgotten) stays unseen and unnamed.
            records: list[RecordRow] = []
            replaced: dict[str, str] = {}   # the id asked for, and the id of what is shown in its place
            notes: list[str] = []
            for record_id in references:
                row = self.store.get(record_id)
                if row is None or not allowed(row):
                    continue
                if row.status == "superseded" and row.superseded_by:
                    standing = self._standing(row)
                    if standing is None:
                        notes.append(f"[{row.id}] was replaced; no active memory that stands in its place was "
                                     "found here.")
                        continue
                    if not allowed(standing):
                        # Not the other project's project_path: this id would then be outside the scope.
                        notes.append(f"[{row.id}] was replaced by a memory outside scope '{scope}'; look this id "
                                     "up again with scope 'everywhere'.")
                        continue
                    replaced[row.id], row = standing.id, standing
                elif row.status != "active":
                    continue
                if all(row.id != shown.id for shown in records):
                    records.append(row)
            records = records[:count]
            self._log_usage("recall", project, cleaned, [row.id for row in records],
                            details={"ms": _since(started), "scope": scope, "limit": count})
            shown_ids = {row.id for row in records}
            notes = [f"[{old}] was replaced by [{new}], shown here." for old, new in replaced.items()
                     if new in shown_ids] + notes
            if not records:
                return "\n".join([f"No active referenced memory is available in scope '{scope}'. "
                                  "For another project's records, use its project_path or scope 'everywhere'.",
                                  *notes])
            return ("\n".join([_format_recall(cleaned, records, project, show_versions=True), *notes])
                    + self._recall_rechecks(records))
        terms = _query_terms(cleaned)
        match = _fts_match(terms)
        if match is None:
            raise MemoryInputError(
                "Recall needs at least one meaningful keyword, such as a system, project, or topic name."
            )
        project = self.project_for(project_path)
        if scope == "project" and project is None:
            raise MemoryInputError("No project was found for this folder, so there is nothing project-scoped to search.")
        project_id = project.id if project is not None else None
        now = _parse_time(self._clock())
        weights, unknown = self._term_weights(terms, project_id=project_id, scope=scope)
        # A missing action noun may be stored as a verb ("deletion" /
        # "deleting"). Try the exact verb form without shortening technical
        # identifiers or changing the word comparisons used for validation.
        for word in list(unknown):
            if word.isalpha() and len(word) >= 7 and word.endswith("tion"):
                verb = _Term((word[:-3] + "ing",))
                alternate, missing = self._term_weights([verb], project_id=project_id, scope=scope)
                if not missing:
                    unknown.remove(word)
                    weights.pop(_Term((word,)))
                    weights.update(alternate)
                    match = _fts_match(list(weights))
        # A concrete filesystem path can answer a location query even when
        # that noun is absent. Keep this a partial match requiring the other
        # keywords, since a path alone does not establish what it is for.
        path_hint = len(unknown) == 1 and unknown[0] in {"location", "path", "folder", "directory"}
        total = sum(weights.values())
        candidates = self.store.search(match, project_id=project_id, scope=scope, limit=max(40, count * 6))
        ranked = []
        for row, rank in candidates:
            tokens = _row_tokens(row)
            covered = [term for term in weights if _covers(tokens, term)]
            share = sum(weights[term] for term in covered) / total
            if path_hint and covered and len(covered) == len(weights) - 1 and _ABSOLUTE_PATH.search(row.text):
                share = max(share, math.nextafter(STRONG_MATCH_SHARE, 0))
            # A partial match of a longer query shares more than one of its keywords.
            if share >= STRONG_MATCH_SHARE or (share >= PARTIAL_MATCH_SHARE and (len(covered) > 1 or len(terms) < 3)):
                ranked.append((share, _score(row, rank, project_id, now), row))
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        records = [row for share, _, row in ranked if share >= STRONG_MATCH_SHARE][:count]
        partial: list[RecordRow] = []
        if len(records) < PARTIAL_MATCHES_SHOWN:
            partial = [row for share, _, row in ranked if share < STRONG_MATCH_SHARE]
            partial = partial[: min(count - len(records), PARTIAL_MATCHES_SHOWN - len(records))]
        if not records and not partial and len(cleaned) >= 3:
            records = self.store.substring_search(cleaned, project_id=project_id, scope=scope, limit=count)
        ways = self._ways_in(cleaned, shown={row.id for row in records + partial}, project_id=project_id,
                             scope=scope, now=now)
        # Only below an answer: below none they were mostly off the point (4 of 9 such answers worse).
        also = self._sharing_some_keywords(
            candidates, list(weights), shown={row.id for row in [*records, *partial, *(row for _, _, row in ways)]},
            room=count - len(records) - len(partial), project_id=project_id, now=now) if records or partial else []
        if len(records) + len(partial) + len(also) >= count:
            also += self._filling_out(candidates, weights, shown=[*records, *partial, *(row for _, _, row in ways), *also],
                                      project_id=project_id, now=now)
        found = [row.id for row in [*records, *partial, *(row for _, _, row in ways), *also]]
        text = _format_recall(cleaned, records, project, partial=partial, unknown=unknown, ways=ways, also=also)
        text += self._observed(cleaned)
        if not records:
            if partial:
                text += "\nRetry with two to four keywords for the specific procedure or capability."
            if scope == "all" and project is not None:
                text += ("\nThis searched this project and global memories. For a related project's procedures, "
                         "use its project_path or scope 'everywhere'.")
        text += self._recall_rechecks([*records, *partial, *(row for _, _, row in ways), *also])
        if scope == "all" and project is not None and records:
            text += self._related_recall_pointers(cleaned, records, project.id)
        # Logged last, so its time is what the agent waited for the answer.
        self._log_usage("recall", project, cleaned, found,
                        details={"ms": _since(started), "scope": scope, "limit": count})
        # An optional request is offered for what the search itself found, as before the added section.
        offers = self._task_lines(project_id=None, record_ids=[row.id for row in [*records, *partial]], broad=False)
        return text + ("\n" + "\n".join(offers) if offers else "")

    # Off for a comparison with the answer as it was before (research and tests); on otherwise.
    sharing_some_keywords = True

    def _sharing_some_keywords(self, candidates: list[tuple[RecordRow, float]], terms: list[_Term], *,
                               shown: set[str], room: int, project_id: str | None,
                               now: datetime) -> list[RecordRow]:
        """Up to ``room`` more of the full-text search's own candidates, best first, for the places the answer
        leaves empty.

        Agents' searches are often several needs in one ("Taskboard production updates local repository snapshot
        deploy Saltbox override"): every keyword counts toward a memory's share, so the longer the search, the
        fewer memories hold half of it. Answers showed 6.3 memories where 8 were asked for, and the one that held
        the missing step was left out or cut to a line. Filling the places in full was better in 52 of 200 real
        searches and worse in none, judged blind; choosing by a small matching model, or matching the catalog's
        headlines and other names too, did no better (docs/research/2026-12-24-search-wording). Each shares at least two of
        the keywords: one shared word is no lead, as in the answer itself."""

        if room <= 0 or not self.sharing_some_keywords:
            return []
        ordered = sorted(((row, rank) for row, rank in candidates if row.id not in shown
                          and sum(_covers(_row_tokens(row), term) for term in terms) >= 2),
                         key=lambda item: _score(item[0], item[1], project_id, now), reverse=True)
        return [row for row, _ in ordered[:room]]

    # How many more notes a full answer may get for keywords few of its notes hold; 0 turns it off.
    filling_out = 2
    # A keyword this many shown notes hold is answered well enough.
    WELL_COVERED = 3
    # The share of the search's weight that the thinly covered keywords of a further note must hold.
    FILLING_OUT_SHARE = 0.08

    def _filling_out(self, candidates: list[tuple[RecordRow, float]], weights: dict[_Term, float], *,
                     shown: list[RecordRow], project_id: str | None, now: datetime) -> list[RecordRow]:
        """Up to ``filling_out`` more of the search's own candidates for an answer whose places are all taken.

        A search that names several things can be filled by notes about one of them. Each note added holds
        keywords that fewer than ``WELL_COVERED`` of the notes shown hold, the weightiest first, and at least two
        keywords in all. What was shown before stays, in its place (docs/research/2026-12-26-fuller-answers)."""

        if not self.filling_out or not weights:
            return []
        least = self.FILLING_OUT_SHARE * sum(weights.values())
        times = dict.fromkeys(weights, 0)
        for row in shown:
            tokens = _row_tokens(row)
            for term in weights:
                times[term] += _covers(tokens, term)
        have, waiting = {row.id for row in shown}, []
        for row, rank in candidates:
            if row.id in have:
                continue
            tokens = _row_tokens(row)
            held = [term for term in weights if _covers(tokens, term)]
            if len(held) >= 2:
                waiting.append((held, _score(row, rank, project_id, now), row))

        def adds(held: list[_Term]) -> float:
            return round(sum(weights[term] for term in held if times[term] < self.WELL_COVERED), 6)

        picked: list[RecordRow] = []
        while waiting and len(picked) < self.filling_out:
            best = max(waiting, key=lambda item: (adds(item[0]), item[1]))
            if not adds(best[0]) or adds(best[0]) < least:
                break
            picked.append(best[2])
            waiting.remove(best)
            for term in best[0]:
                times[term] += 1
        return picked

    def _observed(self, query: str) -> str:
        """What linked sources (LibreNMS) report now about the devices a search names, polled without a model."""

        try:
            from . import sources

            named = [system["id"] for system in _named_systems(query, self.store.systems_list())]
            rows = sources.named(self.store, query, named)
        except Exception:   # a reading of linked sources never stops a recall
            return ""
        if not rows:
            return ""
        text = ("\nWhat linked sources report about it (KnowItAll2 polls them; current as of the date shown):\n"
                + "\n".join("- " + sources.summary_line(row) for row in rows))
        try:
            from .sources import lookups

            asks = lookups.hints(self.store, rows, agent=getattr(self, "agent", None))
        except Exception:   # a hint never stops a recall
            asks = []
        if asks:
            text += ("\nWhat can be asked of them live now, for what changes (outages, power, state; answers are "
                     "not kept):\n" + "\n".join(line if line.startswith("(") else "- " + line for line in asks))
        try:
            said = lookups.noted(self.store, rows, agent=getattr(self, "agent", None))
        except Exception:   # a note never stops a recall
            said = []
        if said:
            text += ("\nWhat was noted about them (someone's note of what a machine is for, not what a source "
                     "reported; it hides no outage):\n"
                     + "\n".join(line if line.startswith("(") else "- " + line for line in said))
        return text

    def _ways_in(self, query: str, *, shown: set[str], project_id: str | None, scope: str,
                 now: datetime) -> list[tuple[str, str, RecordRow]]:
        """How to reach the systems a search names: up to ``WAYS_IN_SHOWN`` memories filed under them as how to
        reach it or where its sign-in is kept, in that order and taking turns between the systems, leaving out what
        the search already shows. Each comes with its system's name and facet. (How-tos in general are left out:
        measured on real searches, they added text without reaching more systems, 2026-12-05.)"""

        named = _named_systems(query, self.store.systems_list())
        if not named:
            return []
        names = {system["id"]: system["name"] for system in named}
        waiting: dict[str, list[tuple[int, float, float, str, RecordRow, str]]] = {system_id: [] for system_id in names}
        visible = dict.fromkeys(names, 0)
        for row, system_id, facet in self.store.ways_in(list(names), _WAYS_IN_FACETS, project_id=project_id,
                                                        scope=scope):
            if row.id in shown:
                visible[system_id] += 1
                continue
            # How to reach it first, then where the sign-in is kept; the likeliest to hold (verified, recently
            # confirmed) first, then the most recently confirmed.
            waiting[system_id].append((_WAYS_IN_FACETS.index(facet), -_score(row, -1.0, project_id, now),
                                       -_confirmed_moment(row), row.id, row, facet))
        # A system whose ways in the answer already shows enough of gets no more.
        queues = [(names[system_id], [(item[5], item[4]) for item in sorted(items, key=lambda item: item[:4])],
                   max(0, WAYS_IN_PER_SYSTEM - visible[system_id])) for system_id, items in waiting.items()]
        picked: list[tuple[str, str, RecordRow]] = []
        while len(picked) < WAYS_IN_SHOWN and any(rows and room for _, rows, room in queues):
            for index, (name, rows, room) in enumerate(queues):
                if rows and room and len(picked) < WAYS_IN_SHOWN:
                    facet, row = rows.pop(0)
                    picked.append((name, facet, row))
                    queues[index] = (name, rows, room - 1)
        return picked

    # How many replacements of a replaced memory are followed: far more than any memory has had.
    REPLACEMENT_STEPS = 25

    def _standing(self, row: RecordRow) -> RecordRow | None:
        """The active memory that stands in the place of a replaced one, through each replacement in turn; None
        when the last one is retired or missing, or the steps go round or do not end (a pair synced out of
        order may name each other)."""

        seen: set[str] = set()
        current: RecordRow | None = row
        while (current is not None and current.status == "superseded" and current.superseded_by
               and current.id not in seen and len(seen) < self.REPLACEMENT_STEPS):
            seen.add(current.id)
            current = self.store.get(current.superseded_by)
        return current if current is not None and current.status == "active" else None

    def _related_recall_pointers(self, query: str, matches: list[RecordRow], project_id: str) -> str:
        """Offer bounded leads for an exact identity already present in a strong scoped match."""
        query_terms = _tokens(query)
        subjects = {tuple(_tokens(subject)) for row in matches for subject in row.subjects}
        query_identifiers = {tuple(_tokens(match[0])) for match in _DEVICE_IDENTIFIER.finditer(query)}
        subjects = {words for words in subjects if words in query_identifiers
                    or (2 <= len(words) <= 5 and _covers(query_terms, _Term(words)))}
        identifiers = {words for row in matches for match in _DEVICE_IDENTIFIER.finditer(row.text)
                       if (words := tuple(_tokens(match[0]))) in query_identifiers
                       and ("-" in match[0] or re.search(r"\d[a-z]", match[0], re.I)
                            or (any(letter.isupper() for letter in match[0]) and not match[0].isupper()))}
        anchors = [min(words, key=lambda item: (-len(item), item)) for words in (identifiers, subjects) if words]
        for anchor in dict.fromkeys(anchors):
            candidates = self.store.search(f'"{" ".join(anchor)}"', project_id=project_id, scope="everywhere",
                                           limit=RELATED_RECALL_MATCH_LIMIT + 1, other_projects=True)
            if len(candidates) > RELATED_RECALL_MATCH_LIMIT:
                continue
            related = {}
            for row, _ in candidates:
                if (PROVISIONAL_TAG in row.tags or (anchor not in identifiers
                        and not any(tuple(_tokens(subject)) == anchor for subject in row.subjects))):
                    continue
                related.setdefault(row.project_id, row)
            if 0 < len(related) <= RELATED_RECALL_LIMIT:
                lines = ["\nRelated project records (check identity, date and applicability before use). "
                         "Open by memory ID with scope 'everywhere':"]
                lines.extend(f"- [{row.id}] {_scope_label(row, None)} | {_provenance(row)}" for row in related.values())
                return "\n".join(lines)
        return ""

    def _conflict_notice(self, shown: list[str]) -> str:
        conflicts = self.store.conflicting_ids(shown)
        if not conflicts:
            return ""
        return "Check before relying on these memories. An unresolved conflict affects " + ", ".join(
            f"[{key}]" for key in conflicts) + "."

    def _recall_rechecks(self, records: list[RecordRow]) -> str:
        if not records:
            return ""
        from .learning.maintenance import recall_rechecks

        notice = self._conflict_notice([row.id for row in records])
        return ("\n" + notice if notice else "") + "".join(f"\n[{target}] has an unresolved recheck against [{evidence}]. "
                       "Check both records before relying on the disputed detail."
                       for target, evidence in recall_rechecks(self, records))

    def nearest(
        self, text: str, *, project_id: str | None, scope: str = "all", limit: int = 8,
        exclude: Iterable[str] = (),
    ) -> list[tuple[float, RecordRow]]:
        """The active memories most like ``text``, best first, each with the share of ``text``'s keywords it holds
        (rarer keywords count more, as in recall).

        This is how a new memory meets the ones it may repeat: nine in ten repeats had the earlier copy among the
        top five, where the newest memories of a project or the excerpt's own words found almost none
        (2026-10-13).
        """

        terms = _query_terms(" ".join(_tokens(text)))
        match = _fts_match(terms)
        if match is None:
            return []
        weights, _unknown = self._term_weights(terms, project_id=project_id, scope=scope)
        total = sum(weights.values()) or 1.0
        skip = set(exclude)
        found = []
        for row, _rank in self.store.search(match, project_id=project_id, scope=scope, limit=max(20, limit * 3)):
            if row.id in skip:
                continue
            tokens = _row_tokens(row)
            share = sum(weight for term, weight in weights.items() if _covers(tokens, term)) / total
            found.append((share, row))
        found.sort(key=lambda item: item[0], reverse=True)
        return found[:limit]

    def _term_weights(
        self, terms: list[_Term], *, project_id: str | None, scope: str,
    ) -> tuple[dict[_Term, float], list[str]]:
        """How much each keyword tells memories apart (rarer counts more), and the keywords no memory contains.

        A keyword no memory contains still counts, fully: a memory that lacks
        most of what was asked for is not a match, however common its one
        shared word.
        """

        total = max(1, self.store.count_active(project_id=project_id, scope=scope))
        weights: dict[_Term, float] = {}
        unknown: list[str] = []
        for term in terms:
            documents = self.store.count_matching(_fts_match([term]) or "", project_id=project_id, scope=scope)
            if not documents:
                unknown.append(" ".join(term.tokens))
            weights[term] = math.log(1 + total / (documents or 0.5))
        return weights, unknown

    def said_again(self, known: RecordRow, text: str, *, subjects: Iterable[str] = (), source: str = "inferred",
                   session: str | None = None, evidence_at: str | None = None, undated: bool = False) -> RecordRow:
        """Count the user's words for a preference ``known`` holds, said again in another chat.

        The words are kept as a memory replaced at once by ``known`` (``SAID_AGAIN``), so they sync, keep their
        date, and count toward how many chats the preference was said in (``Store.said_in_sessions``), even when
        they are word for word the same. When the words are the user's own and ``known`` is not (an agent's
        paraphrase), the user's words take its place instead: they hold the preference and its count, and
        ``known`` is counted on them. ``evidence_at``: when the user said them (a chat learned late, F3).
        """

        body = _checked_body(text)
        now = self._clock()
        record_id = self._new_id()
        verification = VERIFICATION_FOR_SOURCE[source]
        holds = verification == "user_stated" and known.verification != "user_stated"
        subject_list, tag_list = _clean_labels(subjects, "subjects"), [PREFERENCE_TAG]
        if holds:
            have = {label.casefold() for label in known.subjects}
            subject_list = [*known.subjects, *(label for label in subject_list if label.casefold() not in have)]
            tag_list = [*known.tags, *([] if PREFERENCE_TAG in known.tags else [PREFERENCE_TAG])]
        _refuse_secrets(body, subject_list, tag_list)
        with self.store.transaction():
            self.store.insert_record(
                record_id=record_id, kind="decision" if holds and known.kind == "decision" else "note", text=body,
                subjects=subject_list[:MAX_LABELS], tags=tag_list,
                scope=known.scope, project_id=known.project_id, verification=verification,
                source_kind="user" if source == "user" else "agent", source_agent=self.agent, source_session=session,
                content_hash=_content_hash(body, known.scope, known.project_id), now=now,
                confirmed_at=evidence_time(evidence_at, now), undated=undated,
            )
            # The words are the user's own, or no stronger than the preference that holds them; were the gate ever
            # to refuse, the words stand beside the preference and the event says so.
            actor = "user" if source == "user" else "learner"
            if holds:
                done = self.supersede_checked(known.id, record_id, actor=actor, operation="said_again",
                                              reason=f"{SAID_AGAIN} [{record_id}]")
            else:
                done = self.supersede_checked(record_id, known.id, actor=actor, operation="said_again",
                                              reason=f"{SAID_AGAIN} [{known.id}]")
                if PREFERENCE_TAG not in known.tags:
                    self.store.set_tags(known.id, [*known.tags, PREFERENCE_TAG], now=now)
            # The memory that holds the preference first.
            self.record_event("remember", body, outcome="said again" if done == self.ALLOWED else f"saved ({done})",
                              project_id=known.project_id, session=session,
                              record_ids=[record_id, known.id] if holds else [known.id, record_id],
                              details={"kind": "note", "source": source})
        record = self.store.get(record_id)
        assert record is not None
        return record

    # Full replacements and retirements check authority and retention here (review 2026-10-24, R1). Exact edits
    # use the same replacement_refusal policy, and build the successor from the original text after validating
    # the edits. Rejoining twin rows and promoting the user's own note to a rule retain identical content.
    #
    # ``actor``: "user" for the user's own choice (the app, an answer, the CLI run for the user), which the gates
    # let through; "agent" for an agent's remember or settle report; "learner" for the final pass and
    # reconciliation; "maintenance" for upkeep. ``operation``: what the newer memory is to the older one, one of
    # two classes: a consolidation, where the newer memory stands for the
    # older one and so must keep every detail of it; or a correction, where the point is to change a detail (a
    # new address, a settled conflict, a newer statement, a rewritten rule), allowed on the evidence alone. An
    # operation of neither class is refused: a new path must say which it is.
    MERGE_OPERATIONS = frozenset({"merge", "duplicate", "repeat", "combine"})
    CORRECTION_OPERATIONS = frozenset({"correct", "outdated", "settle", "replace", "rule", "said_again"})
    # Corrections that rewrite on their own: a tool rule written again from the lessons it names, and the user's
    # words said again (``same_statement``). Every other correction keeps what it does not correct.
    REWRITE_OPERATIONS = frozenset({"rule", "said_again"})
    ALLOWED = "done"
    DROPS_DETAILS = "it would drop details it does not correct"

    def may_supersede_checked(self, older: RecordRow, newer: RecordRow, *, actor: str, operation: str,
                              verification: str | None = None, disputed: str | None = None) -> tuple[bool, str]:
        """Whether ``newer`` may take the place of ``older``: (allowed, why not).

        The user's own choice always may. Otherwise the evidence must be at least as strong and the user's
        words give way only as ``may_replace_unasked`` allows (a rule only to a rule); and when the newer memory
        is to stand for the older one (``MERGE_OPERATIONS``), it must keep every name, number, and "not" the
        older one has (``maintenance.keeps_everything``), since a replacement may reword but never lose. A
        correction (``CORRECTION_OPERATIONS``) may change details, but never on weaker evidence: the final
        pass's correction whose evidence came out weaker than what it corrects stands beside it, with a
        question for the user. And it changes only what is wrong: one
        that drops the older memory's other claims is refused (``maintenance.correction_drops``; ``disputed``
        is the final pass's quote of what is wrong), unless it rewrites on its own (``REWRITE_OPERATIONS``).
        A memory may hold several claims, and a correction of one of them silently lost the others.
        """

        if actor == "user":
            return True, ""
        if operation not in self.MERGE_OPERATIONS and operation not in self.CORRECTION_OPERATIONS:
            return False, f"unknown operation {operation!r}"
        if refusal := replacement_refusal(older, newer, verification=verification):
            return False, refusal
        if operation in self.MERGE_OPERATIONS:
            from .learning.maintenance import keeps_everything

            if not keeps_everything([older.text], newer.text):
                return False, "it would lose details"
        elif operation not in self.REWRITE_OPERATIONS and self.correction_drops(older, newer.text, disputed=disputed):
            return False, self.DROPS_DETAILS
        return True, ""

    @staticmethod
    def correction_drops(older: RecordRow, text: str, *, disputed: str | None = None) -> list[str]:
        """What a correction of ``older`` to ``text`` changes beyond one detail (the rule:
        ``maintenance.correction_drops``)."""

        from .learning.maintenance import correction_drops

        return correction_drops(older.text, text, disputed=disputed)

    def supersede_checked(self, older_id: str, newer_id: str, *, actor: str, operation: str,
                          reason: str | None = None, disputed: str | None = None) -> str:
        """Put ``newer`` in the place of ``older`` when the rules allow. Returns ``ALLOWED``, or why not; nothing
        is changed when refused, and the caller decides what to do instead (keep both, ask the user)."""

        older, newer = self.store.get(older_id), self.store.get(newer_id)
        if older is None or newer is None or older.status != "active" or older.id == newer.id:
            return "not active"
        allowed, why = self.may_supersede_checked(older, newer, actor=actor, operation=operation, disputed=disputed)
        if not allowed:
            return why
        self.store.supersede(older.id, newer.id, now=self._clock(), reason=reason)
        return self.ALLOWED

    def retire_checked(self, record_id: str, *, actor: str, reason: str | None = None) -> str:
        """Retire ``record`` when the rules allow: the user's own choice always; anyone else never retires what
        the user stated other than a plain fact about a system (``in_users_words``), the same line ``forget``
        draws. Returns ``ALLOWED``, or why not; nothing is changed when refused."""

        record = self.store.get(record_id)
        if record is None or record.status != "active":
            return "not active"
        if actor != "user" and in_users_words(record):
            return "the user's own words"
        self.store.retire(record.id, reason=reason, now=self._clock())
        return self.ALLOWED

    def forget(self, record_id: str, *, reason: str | None = None, by_user: bool = False) -> str:
        """Retire a memory. Only the user's own request (``by_user``, such as the app's) retires a rule,
        preference, or decision in the user's words; anyone else's opens a question for the user, with the
        reason given. Something the user said about a system is evidence an agent may find wrong."""

        identifier = (record_id or "").strip().strip("[]")
        if not identifier:
            raise MemoryInputError("forget needs the id of a memory, such as k-1a2b3c4d5e.")
        # Redacted before it is cut short, so the cut never hides a secret's shape (review 2026-10-24, F-16).
        note = _clean_text(redact(reason or ""))[:200] or None
        stated = self.store.get(identifier)
        if not by_user and stated is not None and stated.status == "active" and in_users_words(stated):
            return self._ask_before_forgetting(stated, note)
        if self.store.retire(identifier, reason=note, now=self._clock()):
            record = self.store.get(identifier)
            assert record is not None
            self.record_event(
                "forget", record.text, outcome="retired", project_id=record.project_id, record_ids=[identifier],
                details={"reason": note} if note else None,
            )
            return f"Forgot [{identifier}]: {_shorten(record.text, 120)}"
        record = self.store.get(identifier)
        if record is None:
            raise MemoryInputError(f"There is no memory [{identifier}].")
        raise MemoryInputError(f"[{identifier}] is already {record.status}.")

    def _ask_before_forgetting(self, stated: RecordRow, reason: str | None) -> str:
        from . import review

        question_id = review.ask_to_forget(self, stated, reason=reason)
        self.record_event(
            "forget", stated.text, outcome="asked the user", project_id=stated.project_id, record_ids=[stated.id],
            details={"reason": reason, "question": question_id} if reason else {"question": question_id},
        )
        return (
            f"[{stated.id}] is the user's own statement, so it was not forgotten: KnowItAll2 asks the user whether "
            f"it is still true (question [{question_id}]). If the user just asked for this, record their choice: "
            f"answer {question_id} forget"
        )

    def restore(self, record_id: str, *, by_user: bool = False) -> str:
        """Bring back a retired or superseded memory.

        On the user's own word (``by_user``: the app, or the command line run
        for the user) the restored memory counts as the user's statement, so
        maintenance never removes it again without asking. Restored by an
        agent, it keeps the verification it had: an agent's restore never makes
        something the user's own words (review 2026-10-24, F-04).
        """

        identifier = (record_id or "").strip().strip("[]")
        record = self.store.get(identifier)
        if record is None:
            raise MemoryInputError(f"There is no memory [{identifier}].")
        if record.status == "active":
            raise MemoryInputError(f"[{identifier}] is already active.")
        if not by_user and in_users_words(record):
            # Only the user brings back their own rule, preference, or decision: an agent's restore would undo
            # the user's retirement of it.
            return (f"[{identifier}] is in the user's own words; only the user restores it (the app, or "
                    f"`restore {identifier} --by-user` when the user just asked for this).")
        # The user's restore vouches for it now; an agent's only undoes a retirement and keeps its date (F3).
        self.store.restore(identifier, verification="user_stated" if by_user else record.verification,
                           now=self._clock(), confirmed=by_user)
        self.record_event("restore", record.text, outcome="restored", project_id=record.project_id, record_ids=[identifier])
        text = f"Restored [{identifier}]: {_shorten(record.text, 120)}"
        if record.superseded_by:
            replacement = self.store.get(record.superseded_by)
            if replacement is not None and replacement.status == "active":
                text += f"\n[{replacement.id}], which had replaced it, is also still active; forget it if it is wrong."
        return text

    def confirm(self, record_id: str) -> str:
        """The user vouches for a memory, which makes it their own statement."""

        record = self._active(record_id)
        if record.verification == "user_stated":
            return f"[{record.id}] is already your own statement."
        self.store.confirm(record.id, verification="user_stated", now=self._clock())
        self.record_event("confirm", record.text, outcome="confirmed", project_id=record.project_id,
                          record_ids=[record.id])
        return f"Confirmed [{record.id}] as your own statement."

    def correct(self, record_id: str, text: str) -> RememberResult:
        """Replace a memory with the user's own wording, keeping its kind, labels, and scope."""

        record = self._active(record_id)
        project = None
        if record.scope == "project" and record.project_id:
            project = ProjectIdentity(record.project_id, record.project_name or record.project_id, Path(""), None)
        from .commands import RULE_TAG, RULES_AGENT, rule_provenance

        if RULE_TAG in record.tags and record.source_agent == RULES_AGENT:
            # A tool rule in the user's words stays a rule, written as the rule writer writes one, naming the
            # lessons it came from (review b, F-L4).
            writer = Memory(self.store, agent=RULES_AGENT, clock=self._clock)
            result = writer.remember(
                " ".join(text.split()).rstrip() + rule_provenance(record.text), kind=record.kind,
                subjects=record.subjects, tags=[tag for tag in record.tags if tag != RULE_TAG], reserved_tags=[RULE_TAG],
                scope=record.scope, source="user", replaces=record.id, project=project, detect_project=False,
            )
        else:
            result = self.remember(
                text, kind=record.kind, subjects=record.subjects, tags=record.tags, scope=record.scope, source="user",
                replaces=record.id, project=project, detect_project=False,
            )
        if result.status == "already_known" and result.replaced is None:
            raise MemoryInputError("That is exactly what the memory already says.")
        return result

    def _active(self, record_id: str) -> RecordRow:
        identifier = (record_id or "").strip().strip("[]")
        record = self.store.get(identifier)
        if record is None:
            raise MemoryInputError(f"There is no memory [{identifier}].")
        if record.status != "active":
            raise MemoryInputError(f"[{identifier}] is {record.status}; restore it first.")
        return record

    def move(self, record_id: str, project: ProjectIdentity, *, system_id: str | None = None) -> str:
        """File a project memory under another project, such as one learned in a chat opened in another folder.

        ``system_id`` also files it under that system in the catalog, keeping its headline and part.
        """

        record = self._active(record_id)
        if record.scope != "project":
            raise MemoryInputError(f"[{record.id}] is shared by every project; only a project memory can be moved.")
        if record.project_id == project.id:
            return f"[{record.id}] is already filed under project {project.name}."
        content_hash = _content_hash(record.text, "project", project.id)
        now = self._clock()
        before = record.project_name or record.project_id
        # The check and the move are one transaction, so two moves at once leave one copy.
        with self.store.transaction():
            duplicate = self.store.find_active_duplicate(content_hash, text=record.text)
            if duplicate is not None:
                raise MemoryInputError(f"Project {project.name} already has this memory as [{duplicate.id}]; "
                                       f"forget [{record.id}] instead.")
            self.store.ensure_project(project, now)
            if not self.store.move_record(record.id, project_id=project.id, content_hash=content_hash, now=now):
                raise MemoryInputError(f"[{record.id}] is no longer active; it was not moved.")
            note = self.store.notes_for([record.id]).get(record.id)
            if system_id is not None and note is not None and note["system_id"] != system_id:
                self.store.set_note(record.id, headline=note["headline"], system_id=system_id, facet=note["facet"],
                                    written_by=note["written_by"], now=now)
        self.record_event("move", record.text, outcome="moved", project_id=project.id, record_ids=[record.id],
                          details={"from": before, "to": project.name})
        return f"Moved [{record.id}] from project {before} to project {project.name}."

    def rejoin(self, project: ProjectIdentity, *, dry_run: bool = False) -> Rejoined | None:
        """File what was saved in a folder before its repository had a remote under the project it is now.

        A repository without a remote is known by its folder (``identity.path_project_id``); once it has
        one, by the remote, like every copy of it. What the folder's old project holds follows: its
        memories (retired and replaced ones too, so a restore brings one back here), its agent requests,
        and the folder itself. An active memory the project already has is kept as replaced by that one.
        The old project's entry stays, empty, since projects are never deleted across computers; each
        memory travels to a KnowItAll2 server as a move does. Returns None when nothing is left to rejoin.
        """

        if project.remote is None or not project.root.parts:
            return None
        old_id = path_project_id(project.path_key)
        if old_id == project.id:
            return None
        old = self.store.project_row(old_id)
        if old is None or old["remote"] is not None or not self.store.project_holds_anything(old_id):
            return None
        now = self._clock()
        with nullcontext() if dry_run else self.store.transaction():
            records = self.store.project_records(old_id)
            moves = [(record, _content_hash(record.text, "project", project.id)) for record in records]
            twins = {record.id: self.store.find_active_duplicate(content_hash, text=record.text)
                     for record, content_hash in moves if record.status == "active"}
            if not dry_run:
                self.store.ensure_project(project, now)
                for record, content_hash in moves:
                    if record.status != "active":
                        self.store.refile_record(record.id, project_id=project.id, content_hash=content_hash)
                        continue
                    self.store.move_record(record.id, project_id=project.id, content_hash=content_hash, now=now)
                    if twins[record.id] is not None:
                        self.store.supersede(record.id, twins[record.id].id, now=now,
                                             reason=f"the same memory was already filed under project {project.name}")
                self.store.move_project_tasks(old_id, project.id, now=now)
                self.store.move_project_paths(old_id, project.id)
        result = Rejoined(
            project, old_id, tuple(record.id for record in records), active=len(twins),
            duplicates=sum(1 for twin in twins.values() if twin is not None), inactive=len(records) - len(twins),
        )
        if not dry_run and records:
            self.record_event("move", result.describe(), outcome="rejoined", project_id=project.id,
                              record_ids=list(result.record_ids),
                              details={"from": old_id, "to": project.name, "folder": str(project.root)})
        return result

    def rejoin_everywhere(self, *, dry_run: bool = False) -> str:
        """``rejoin`` for every folder KnowItAll2 knows, not only the ones agents work in again.

        A folder that is still there belongs to the project it is now; one that is gone, to the project
        seen there last.
        """

        lines = []
        for project_id, name, path in self.store.all_project_paths():
            folder = Path(path)
            if folder.is_dir():
                project = identify(folder)
            else:
                row = self.store.project_row(project_id)
                project = ProjectIdentity(project_id, name, folder, row["remote"]) if row else None
            result = self.rejoin(project, dry_run=dry_run) if project is not None else None
            if result is not None and result.record_ids:
                lines.append(result.describe(dry_run=dry_run))
        if not lines:
            return "Nothing to rejoin: what each folder's repository saved is filed under the project it is now."
        return "\n".join(lines)

    def history(self, *, limit: int = DEFAULT_HISTORY_LIMIT) -> str:
        """Recently retired and replaced memories, so any removal can be undone."""

        records = self.store.list_inactive(limit=limit)
        if not records:
            return "No memory has been retired or replaced yet."
        lines = ["Recently retired or replaced memories, newest first. Bring one back with: knowitall2 restore <id>"]
        for row in records:
            change = f"replaced by [{row.superseded_by}]" if row.status == "superseded" else "retired"
            why = f" ({_shorten(row.retired_reason, 160)})" if row.retired_reason else ""
            lines.append(f"- [{row.id}] {row.updated_at[:10]} {change}{why}: {_shorten(row.text, 140)}")
        return "\n".join(lines)

    def briefing(
        self, *, project_path: str | Path | None = None, max_characters: int = DEFAULT_BRIEFING_CHARACTERS,
    ) -> str:
        """The session-start briefing: the user's rules, the project's key points, and a table of contents
        of what else is known for the project (its own memories and those of the systems it uses)."""

        started = time.perf_counter()
        project = self.project_for(project_path)
        project_id = project.id if project is not None else None
        title = f"KnowItAll2 briefing for project {project.name}" if project else "KnowItAll2 briefing"
        rules = self.store.list_active(project_id=project_id, scope="all", kinds=("rule",), limit=40)
        rules, instructed = _without_instructed(rules, project)
        rules, elsewhere = self._rules_for_its_systems(rules, project)
        preferences = self._lasting_preferences(project_id)
        tool_rules = self._tool_rules(project_id)
        entries, snapshots = self._contents(project) if project is not None else ([], 0)
        entries = [entry for entry in entries if entry.record.id not in {row.id for row in tool_rules}]
        notice = self._question_notice(project_id)
        from .known import folder_line

        where_everything_is = folder_line(project_path)
        if not rules and not preferences and not entries and not instructed and not elsewhere and not tool_rules:
            self._log_usage("briefing", project, None, [], details={"ms": _since(started)})
            where = "this project" if project else "this folder"
            lines_out = [
                f"{title}\nNothing is stored for {where} yet. Use recall to search all memories, "
                "and remember to save durable facts."
            ]
            if where_everything_is:
                lines_out.append(where_everything_is)
            if notice:
                lines_out.append(notice)
            if project_id is not None:
                lines_out.extend(self._task_lines(project_id=project_id, record_ids=[]))
            return "\n".join(lines_out)
        footer = "Use recall with a few keywords before rediscovering something; save durable facts with remember."
        if where_everything_is:
            footer = where_everything_is + "\n" + footer
        lines = _BoundedLines(max_characters - len(footer) - 48)
        lines.add(title)
        shown: list[str] = []
        if rules:
            lines.add("Your rules:")
            for row in rules:
                if lines.add_item(f"- [{row.id}] {_shorten(row.text, BRIEFING_RULE_CHARACTERS)}"):
                    shown.append(row.id)
        if instructed:
            names = " and ".join(sorted({name for _, name in instructed}))
            verb = "is" if len(instructed) == 1 else "are"
            lines.add(f"({len(instructed)} more of your rules {verb} left out: this project's {names} already says so.)")
        if elsewhere:
            names = ", ".join(sorted(set(elsewhere), key=str.casefold))
            verb = "is" if len(elsewhere) == 1 else "are"
            lines.add(f"({len(elsewhere)} more of your rules {verb} about other systems ({names}); "
                      "recall finds them when you work there.)")
        if preferences:
            lines.add("Your preferences (said in several chats; weigh them with the work at hand):")
            for row, times in preferences:
                if lines.add_item(f"- [{row.id}] {_shorten(row.text, BRIEFING_RULE_CHARACTERS)} (said in {times} chats)"):
                    shown.append(row.id)
        if tool_rules:
            from .commands import rule_summary

            lines.add("Tool rules (how commands behave on this computer, learned in several chats):")
            for row in tool_rules:
                if lines.add_item(f"- [{row.id}] {_shorten(rule_summary(row.text), BRIEFING_TOOL_RULE_CHARACTERS)}"):
                    shown.append(row.id)
        shown += _add_contents(lines, entries, now=self._clock())
        self._log_usage("briefing", project, None, shown, details={"ms": _since(started)})
        omitted = lines.omitted + snapshots
        if omitted:
            lines.force(f"(+{omitted} more; use recall to search.)")
        if notice:
            lines.force(notice)
        if conflict := self._conflict_notice(shown):
            lines.force(conflict)
        if project_id is not None:
            for line in self._task_lines(project_id=project_id, record_ids=[]):
                lines.force(line)
        lines.force(footer)
        return lines.text()

    def _tool_rules(self, project_id: str | None) -> list[RecordRow]:
        """The checked tool rules for this agent's shells, here or everywhere, most recurrent first.

        The study of 2026-10-13 found the briefing the only channel that reaches an agent before its first try
        with no hook at all (Codex), and that two of the three lines it would show were about Claude Code's Bash
        tool, which do not apply to Codex: so the rules are those of this agent's shells.

        Only the rule writer's rules, and only while the lessons they name stand in two chats; their chats are
        counted from those lessons, through what maintenance merged them into, not read from a tag (review
        2026-10-14, E-H1 and E-M1, and b, F-H1); one the user restored or corrected stands on their word.
        """

        from . import commands

        rows = {row.id: row for row in self.store.tagged_active(commands.RULE_TAG, limit=2000)
                if row.kind == "lesson" and row.verification in commands.CHECKED
                and row.source_agent == commands.RULES_AGENT
                and not set(commands.UNCHECKED_TAGS) & set(row.tags)
                and (row.scope == "global" or row.project_id == project_id)}
        lookup = commands.source_lookup(self.store._connection,
                                        [source for row in rows.values() for source in commands.rule_sources(row.text)])
        found = [{**fields, "id": row.id, "chats": chats}
                 for row in sorted(rows.values(), key=lambda row: row.created_at, reverse=True)
                 for fields, chats in [(commands.rule_fields(row.tags),
                                         commands.trusted_chats(row.source_agent, row.verification, row.text, lookup))]
                 if fields is not None and chats]
        return [rows[item["id"]] for item in commands.briefing_rules(found, agent=self.agent,
                                                                     limit=BRIEFING_TOOL_RULES)]

    def project_contents(
        self, project_id: str, *, known: Iterable[str] = (), max_characters: int = CONTENTS_CHARACTERS,
        header: str = MOVED_HEADER,
    ) -> str:
        """For a chat that started in another folder: this project's own rules, key points, and table of
        contents, without the user's global rules (the chat has them). Empty when nothing is stored."""

        project = self.stored_project(project_id)
        if project is None:
            return ""
        known = set(known)
        rules = [row for row in self.store.list_active(project_id=project_id, scope="project", kinds=("rule",),
                                                        limit=20) if row.id not in known]
        rules, _ = _without_instructed(rules, project)
        entries, snapshots = self._contents(project)
        entries = [entry for entry in entries if entry.record.id not in known]
        if not rules and not entries:
            return ""
        lines = _BoundedLines(max_characters)
        lines.add(header.format(name=project.name))
        shown: list[str] = []
        if rules:
            lines.add("The user's rules for this project:")
            for row in rules:
                if lines.add_item(f"- [{row.id}] {_shorten(row.text, BRIEFING_RULE_CHARACTERS)}"):
                    shown.append(row.id)
        shown += _add_contents(lines, entries, header="Also known:", now=self._clock())
        self._log_usage("briefing", project, None, shown)
        if lines.omitted + snapshots:
            lines.force(f"(+{lines.omitted + snapshots} more; use recall to search.)")
        return lines.text()

    def added_since(
        self, projects: Iterable[str], since: str, *, known: Iterable[str] = (), sessions: Iterable[str] = (),
        touched: Iterable[str] | None = None,
    ) -> list[tuple[str, str]]:
        """Memories added from ``since`` on for these projects, newest first, as (id, "System: headline"), leaving
        out ``known`` ones and current-state notes.

        Never what was learned from ``sessions`` (the chat's own): in the 2026-10-13 study, 121 of the 197 items
        listed were what the learner had just written from that same chat, which had found them itself. With
        ``touched`` (the systems the chat named in its commands or the user's words), a shared memory counts only
        when it is about one of them or about the project itself; the project's own memories always count. That
        study's replay (F2) listed 106 items instead of 462, 71% of them about what the chat then worked on
        instead of 20%, and kept every listed item an agent went on to recall that was not the chat's own.
        """

        from .catalog import find_system

        known, sessions = set(known), {session for session in sessions if session}
        relevant = None if touched is None else set(touched)
        systems = self.store.systems_list() if relevant is not None else []
        found: dict[str, tuple[str, str]] = {}
        for project_id in projects:
            project = self.stored_project(project_id)
            if project is None:
                continue
            own = find_system(systems, project.name) if relevant is not None else None
            entries, _ = self._contents(project, since=since, include_rules=True)
            for entry in sorted(entries, key=lambda item: item.record.created_at, reverse=True):
                record = entry.record
                if record.id in known or record.id in found or (record.source_session or "") in sessions:
                    continue
                if relevant is not None and record.scope != "project" and entry.system_id not in relevant and not (
                        own and entry.system_id == own["id"]):
                    continue
                label = "rule" if record.kind == "rule" else entry.group
                note = f" ({PROVISIONAL_LABEL})" if PROVISIONAL_TAG in record.tags else ""
                found[record.id] = (record.created_at, f"{label}: {entry.headline}{note}")
        ordered = sorted(found.items(), key=lambda item: item[1][0], reverse=True)
        return [(record_id, line) for record_id, (_, line) in ordered]

    def learned_in(self, sessions: Iterable[str], *, known: Iterable[str] = (),
                   limit: int = 5) -> list[tuple[str, str]]:
        """What learning saved from ``sessions`` (a chat's own) and still holds, newest first, as (id, line); a
        memory not yet checked by the final pass is marked so. Current-state notes and ``known`` ones are left out.
        """

        known = set(known)
        found: dict[str, RecordRow] = {}
        for session in dict.fromkeys(session for session in sessions if session):
            for row in self.store.from_session(session, limit=limit + len(known) + 20):
                if row.id not in known:
                    found.setdefault(row.id, row)
        rows = list(found.values())
        notes = self.store.notes_for([row.id for row in rows])
        lines: list[tuple[str, str, str]] = []
        for row in rows:
            note = notes.get(row.id) or {}
            if note.get("facet") == "status":
                continue
            group = note.get("system_name") or "Other"
            headline = _headline(note.get("headline") or row.text, group)
            label = "" if group == "Other" else f"{group}: "
            checked = " (not yet checked)" if PROVISIONAL_TAG in row.tags else ""
            lines.append((row.created_at, row.id, f"[{row.id}] {label}{headline}{checked}"))
        lines.sort(key=lambda item: item[0], reverse=True)
        return [(record_id, line) for _, record_id, line in lines[:limit]]

    def stored_project(self, project_id: str) -> ProjectIdentity | None:
        row = self.store.project_row(project_id)
        if row is None:
            return None
        paths = self.store.project_paths(project_id)
        return ProjectIdentity(project_id, row.get("name") or project_id, Path(paths[0]) if paths else Path(""),
                               row.get("remote"))

    def _contents(
        self, project: ProjectIdentity, *, since: str | None = None, include_rules: bool = False,
    ) -> tuple[list[_Entry], int]:
        """What is known for a project, most useful first, and how many current-state notes were left out."""

        from .catalog import find_system

        own = find_system(self.store.systems_list(), project.name)
        entries, snapshots = [], 0
        for item in self.store.contents(project.id, extra_systems=[own["id"]] if own else [], since=since,
                                        include_rules=include_rules):
            record = item["record"]
            facet = item["facet"] or _KIND_FACETS.get(record.kind, "other")
            if facet == "status":
                snapshots += 1
                continue
            group = item["system_name"] or "Other"
            entries.append(_Entry(record, _headline(item["headline"] or record.text, group), facet, group,
                                  item["weight"] + (1000 if own and item["system_id"] == own["id"] else 0),
                                  item["system_id"]))
        entries.sort(key=_entry_order)
        return entries, snapshots

    def _rules_for_its_systems(
        self, rules: list[RecordRow], project: ProjectIdentity | None,
    ) -> tuple[list[RecordRow], list[str]]:
        """Split off the user's shared rules filed under a system this project's memories are not about.

        A rule about administering one system (say, gating GitLab behind a sign-in) would otherwise lead
        every project's briefing. Rules not filed under a system, the project's own, and rules tagged
        ``everywhere`` (a policy such as where every project keeps its credentials) always stay.
        Returns the rules kept and the system name of each one left out.
        """

        if project is None:
            return rules, []
        from .catalog import find_system

        shared = [row.id for row in rules if row.scope == "global"]
        notes = self.store.notes_for(shared) if shared else {}
        if not any(note.get("system_id") for note in notes.values()):
            return rules, []
        used = self.store.project_system_ids(project.id)
        own = find_system(self.store.systems_list(), project.name)
        if own:
            used.add(own["id"])
        kept, elsewhere = [], []
        for row in rules:
            note = notes.get(row.id) or {}
            system = note.get("system_id")
            everywhere = EVERYWHERE_TAG in (tag.casefold() for tag in row.tags)
            if row.scope == "global" and system and system not in used and not everywhere:
                elsewhere.append(note.get("system_name") or "another system")
            else:
                kept.append(row)
        return kept, elsewhere

    def _task_lines(self, *, project_id: str | None, record_ids: list[str], broad: bool = True) -> list[str]:
        """At most one optional request for the agent, when one fits this project or these memories: any, in a
        briefing; one about what it found, below a search. One that cannot be counted as shown is not shown."""

        from . import review

        offer = review.offer_tasks if self._later is None else review.choose_tasks
        try:
            tasks = offer(self.store, project_id=project_id, record_ids=record_ids, now=self._clock(), broad=broad)
        except Exception:
            return []
        if not tasks:
            return []
        lines = [TASK_OFFER_HEADER, *(f"- [{task['id']}] {task['prompt']}" for task in tasks)]
        if self._later is not None:
            self._uncounted.append(("\n".join(lines), tasks))
        return lines

    def promote_rule(self, note: RecordRow, text: str) -> RecordRow:
        """Make a proposed rule a real one on the user's word, superseding the note."""

        body = _checked_body(text)
        _refuse_secrets(body, note.subjects, note.tags)
        now = self._clock()
        with self.store.transaction():
            record_id = self._new_id()
            self.store.insert_record(
                record_id=record_id, kind="rule", text=body, subjects=note.subjects, tags=note.tags,
                scope=note.scope, project_id=note.project_id, verification="user_stated", source_kind="user",
                source_agent=self.agent, content_hash=_content_hash(body, note.scope, note.project_id), now=now,
            )
            self.store.supersede(note.id, record_id, now=now)
        record = self.store.get(record_id)
        assert record is not None
        return record

    def _lasting_preferences(self, project_id: str | None) -> list[tuple[RecordRow, int]]:
        """The user's preferences said in enough chats to last, global or this project's, most often said first.

        Said once, a preference is one memory among others; said again in other chats, it is how the user works.
        Only one held in the user's own words is theirs: an agent's paraphrase is not listed.
        """

        found = []
        for row in self.store.list_active(project_id=project_id, scope="all", kinds=("note", "decision"), limit=500):
            if PREFERENCE_TAG in row.tags and row.verification == "user_stated":
                times = self.store.times_said(row.id)
                if times >= LASTING_PREFERENCE_CHATS:
                    found.append((row, times))
        found.sort(key=lambda item: (-item[1], item[0].created_at))
        return found[:BRIEFING_PREFERENCES]

    def _question_notice(self, project_id: str | None) -> str | None:
        """One briefing line about the user's questions about this project's memories, if any; each question is
        told to at most a few chats (``review.for_chat``)."""

        from . import review

        try:
            questions = review.for_chat(self.store, project_id, now=_parse_time(self._clock()))
            if not questions:
                return None
            self._write(lambda: review.offer_in_chat(self.store, questions))
        except Exception:
            return None
        noun = "question" if len(questions) == 1 else "questions"
        return (f"KnowItAll2 has {len(questions)} {noun} about this project's memories for the user. At a natural "
                "point in this chat, show them once with the questions tool.")

    def _new_id(self) -> str:
        while True:
            candidate = "k-" + uuid.uuid4().hex[:10]
            if self.store.get(candidate) is None:
                return candidate

    def record_event(self, kind: str, summary: str, **fields) -> None:
        """Add an entry to the activity journal for this agent; never raises."""

        if self._record_events:
            journal.record(self.store, kind, summary, agent=self.agent, at=self._clock(), **fields)

    def _log_usage(
        self, operation: str, project: ProjectIdentity | None, query: str | None, record_ids: list[str],
        *, details: dict[str, Any] | None = None,
    ) -> None:
        """Count this use for the usefulness report; a metrics problem never breaks a lookup. ``details``: how
        long it took ("ms") and what was asked for, kept with its entry in the activity journal."""

        at, record_ids = self._clock(), list(record_ids)
        self._write(lambda: self._record_use(operation, project, query, record_ids, at, details))

    def _record_use(
        self, operation: str, project: ProjectIdentity | None, query: str | None, record_ids: list[str], at: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        project_id = project.id if project is not None else None
        query = _shorten(redact(query), 200) if query else None
        try:
            self.store.log_usage(
                at=at, operation=operation, agent=self.agent, project_id=project_id,
                query=query, record_ids=record_ids,
            )
        except Exception:
            pass
        where = f" for project {project.name}" if project is not None else ""
        if operation == "recall":
            summary = f'Recall "{query}"{where}: {len(record_ids) or "nothing"} found'
            outcome = "found" if record_ids else "nothing"
        else:
            noun = "memory" if len(record_ids) == 1 else "memories"
            summary = f"Briefing{where}: {len(record_ids)} {noun} shown"
            outcome = "shown" if record_ids else "empty"
        self.record_event(operation, summary, outcome=outcome, project_id=project_id, record_ids=record_ids,
                          details=details)


def _since(started: float) -> int:
    """Milliseconds since ``started`` (``time.perf_counter``)."""

    return round((time.perf_counter() - started) * 1000)


@dataclass(frozen=True)
class _Term:
    """One query keyword, or the parts of a punctuated one (an address, path, or host)."""

    tokens: tuple[str, ...]

    @property
    def prefix(self) -> bool:
        return len(self.tokens) == 1 and len(self.tokens[0]) >= 3


def fts_query(query: str) -> str | None:
    """Build a safe FTS5 query: quoted terms joined by OR, with prefix matching.

    A term containing punctuation becomes a phrase of its parts so that it
    matches the same text the index holds.
    """

    return _fts_match(_query_terms(query))


def significant_words(text: str) -> set[str]:
    """The distinct words of ``text`` that can tell memories apart.

    Stopwords, very short words, bare numbers, and hash-like tokens are left out;
    names with digits, such as host names, are kept.
    """

    return {
        token for token in _tokens(text)
        if len(token) >= 3 and token not in _STOPWORDS and not token.isdigit() and not _HASH_LIKE.fullmatch(token)
    }


def keywords(text: str, *, limit: int) -> list[str]:
    """The most frequent meaningful words of ``text``, for finding related memories.

    Short words, numbers, and long hash-like tokens are skipped; the index's own
    ranking then favors the rarer ones.
    """

    counts: dict[str, int] = {}
    for token in _tokens(text):
        if 4 <= len(token) <= 30 and token not in _STOPWORDS and not any(character.isdigit() for character in token):
            counts[token] = counts.get(token, 0) + 1
    return sorted(counts, key=lambda token: (-counts[token], token))[:limit]


def _query_terms(query: str) -> list[_Term]:
    terms: list[_Term] = []
    for raw in query.split():
        tokens = tuple(_tokens(raw))
        if not tokens or (len(tokens) == 1 and tokens[0] in _STOPWORDS):
            continue
        term = _Term((_stem(tokens[0]),) if len(tokens) == 1 else tokens)
        if term not in terms:
            terms.append(term)
    return terms


def _stem(token: str) -> str:
    """A single keyword without a common ending; recall matches it as a prefix."""

    if token.isdigit():
        return token
    for ending in _ENDINGS:
        root = token[: -len(ending)]
        if token.endswith(ending) and len(root) >= _STEM_MINIMUM and not (ending == "s" and root[-1] in "siu"):
            return root
    return token


def _fts_match(terms: list[_Term]) -> str | None:
    pieces = ['"' + " ".join(term.tokens) + '"' + ("*" if term.prefix else "") for term in terms]
    return " OR ".join(pieces) if pieces else None


def _tokens(text: str) -> list[str]:
    """Casefold, strip accents, and split the way the full-text index does."""

    folded = unicodedata.normalize("NFKD", text.casefold())
    folded = "".join(character for character in folded if not unicodedata.combining(character))
    return [token for token in _TERM_SPLIT.split(folded) if token]


def _row_tokens(row: RecordRow) -> list[str]:
    """A memory's text, subjects, and tags, split the way the index splits them."""

    return _tokens(" ".join([row.text, *row.subjects, *row.tags]))


def _covers(tokens: list[str], term: _Term) -> bool:
    if len(term.tokens) == 1:
        needle = term.tokens[0]
        return any(token == needle or (term.prefix and token.startswith(needle)) for token in tokens)
    width = len(term.tokens)
    return any(tuple(tokens[index:index + width]) == term.tokens for index in range(len(tokens) - width + 1))


class _BoundedLines:
    """Collect output lines without exceeding a character budget."""

    def __init__(self, budget: int) -> None:
        self._budget = max(budget, 120)
        self._lines: list[str] = []
        self._used = 0
        self.omitted = 0

    def add(self, line: str) -> None:
        self._lines.append(line)
        self._used += len(line) + 1

    def add_item(self, line: str) -> bool:
        """Add ``line`` if it fits the budget; report whether it was added."""

        if self._used + len(line) + 1 > self._budget:
            self.omitted += 1
            return False
        self.add(line)
        return True

    def force(self, line: str) -> None:
        self.add(line)

    def remaining(self) -> int:
        return self._budget - self._used

    def text(self) -> str:
        return "\n".join(self._lines)


@dataclass(frozen=True)
class _Entry:
    """One memory in a project's table of contents."""

    record: RecordRow
    headline: str
    facet: str
    group: str
    weight: int
    system_id: str | None = None


def _entry_order(entry: _Entry) -> tuple:
    """Most useful first: the project's own memories, by part of the profile, then the newest."""

    rank = _FACET_ORDER.index(entry.facet) if entry.facet in _FACET_ORDER else len(_FACET_ORDER)
    recency = entry.record.confirmed_at or entry.record.created_at   # an edit is no confirmation (F3)
    return (entry.record.scope != "project", rank, -entry.weight, _descending(recency))


def _descending(text: str) -> tuple[int, ...]:
    return tuple(-ord(character) for character in text)


def _headline(text: str, group: str) -> str:
    """A memory's headline for a table of contents, without its system's name in front."""

    line = " ".join(text.split()).rstrip(".")
    name = group.casefold()
    if group != "Other" and line.casefold().startswith(name):
        rest = line[len(group):]
        for joint in ("'s ", "\u2019s ", ": ", " "):
            if rest.startswith(joint) and rest[len(joint):].strip():
                line = rest[len(joint):]
                break
    return _shorten(line, HEADLINE_CHARACTERS)


def _add_contents(
    lines: "_BoundedLines", entries: list[_Entry], *, header: str = CONTENTS_HEADER, now: str | None = None,
) -> list[str]:
    """Add the key points and the project's latest memories in full, then a table of contents of the rest;
    returns the ids shown. ``now`` sets what counts as latest; without it there is no latest part."""

    shown: list[str] = []
    # A preference said once is not a key point to put before every chat of the project: said in enough chats, it
    # leads the briefing as one of the user's preferences (``_lasting_preferences``); otherwise recall finds it
    # when the work at hand is about it (the user, 2026-12-15: an extra check asked for once must not become one
    # done at every turn).
    pointed = [entry for entry in entries if PREFERENCE_TAG not in entry.record.tags]
    key = [entry for entry in pointed if entry.record.scope == "project"][:KEY_POINTS]
    latest = _latest(pointed, key, now) if now else []
    for title, part in (("Key points for this project:", key), ("Latest for this project:", latest)):
        if not part:
            continue
        lines.add(title)
        for entry in part:
            row = entry.record
            item = f"- [{row.id}] {row.kind}: {_shorten(row.text, BRIEFING_ITEM_CHARACTERS)} ({_briefing_provenance(row)})"
            if lines.add_item(item):
                shown.append(row.id)
    rest = [entry for entry in entries if entry not in key and entry not in latest]
    if not rest:
        return shown
    budget = lines.remaining() - len(header) - 1
    groups: dict[str, list[_Entry]] = {}
    used = 0
    for entry in rest:
        cost = len(entry.headline) + 6 + (0 if entry.group in groups else len(entry.group) + 4)
        if used + cost > budget:
            lines.omitted += 1
            continue
        groups.setdefault(entry.group, []).append(entry)
        used += cost
    if not groups:
        return shown
    lines.add(header)
    order = sorted(groups, key=lambda name: (name == "Other", -len(groups[name])))
    for name in order:
        lines.add(f"- {name}:")
        for entry in groups[name]:
            lines.add(f"  - {entry.headline}")
            shown.append(entry.record.id)
    return shown


def _latest(entries: list[_Entry], key: list[_Entry], now: str) -> list[_Entry]:
    """The project's newest memories from the last few days, which the key points (how-tos first) miss.

    What a chat just found is what the next chat in the project most likely needs, and the table of
    contents would give it only a shortened headline.
    """

    cutoff = _parse_time(now) - timedelta(hours=LATEST_HOURS)
    recent = [entry for entry in entries if entry.record.scope == "project" and entry not in key
              and _parse_time(entry.record.created_at) >= cutoff]
    recent.sort(key=lambda entry: entry.record.created_at, reverse=True)
    return recent[:LATEST_SHOWN]


def _without_instructed(
    rules: list[RecordRow], project: ProjectIdentity | None,
) -> tuple[list[RecordRow], list[tuple[RecordRow, str]]]:
    """Split off the rules the project's own instruction files already state, which agents read anyway."""

    sections = _instruction_sections(project)
    if not sections:
        return rules, []
    kept, instructed = [], []
    for row in rules:
        found = None
        if len(significant_words(row.text)) >= _INSTRUCTED_MINIMUM_WORDS:
            found = next((name for name, section in sections if _states(section, row.text)), None)
        if found:
            instructed.append((row, found))
        else:
            kept.append(row)
    return kept, instructed


_NEGATIONS = frozenset({"not", "never", "don't", "dont", "doesn't", "doesnt", "ignore", "skip", "except",
                        "unless", "instead", "no", "nor", "without"})


def _states(section: str, rule: str) -> bool:
    """Whether a section of an instruction file states ``rule``: copied word for word into a paragraph that
    does not turn it around ("the following rule does NOT apply here: ...")."""

    allowed = {word.lower() for word in re.findall(r"[A-Za-z']+", rule)}
    for paragraph in re.split(r"\n\s*\n|\n\s*(?=[-*+]\s|\d+[.)]\s)", section):
        if quoted_in(rule, [paragraph]):
            words = {word.lower() for word in re.findall(r"[A-Za-z']+", paragraph)}
            if not (words - allowed) & _NEGATIONS:
                return True
    return False


def _instruction_sections(project: ProjectIdentity | None) -> list[tuple[str, str]]:
    """Each section of the project's AGENTS.md and CLAUDE.md, by file name."""

    if project is None or not str(project.root) or str(project.root) == ".":
        return []
    sections = []
    for name in _INSTRUCTION_FILES:
        path = Path(project.root) / name
        try:
            if not path.is_file() or path.stat().st_size > _INSTRUCTION_FILE_LIMIT:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for part in re.split(r"(?m)^(?=#)", text):
            if part.strip():
                sections.append((name, part))
    return sections


def _briefing_provenance(row: RecordRow) -> str:
    date = (row.confirmed_at or row.created_at)[:10]
    said = f"stated by the user, {date}" if row.verification == "user_stated" else f"{row.verification}, {date}"
    return said + _provisional(row)


# How a provisional memory is labelled wherever it is shown: about one in five was wrong or out of date by the end
# of its chat in the replay (2026-10-13), so agents treat it as a lead until the final pass has reviewed it.
PROVISIONAL_LABEL = "from a chat still in progress; may change"


DISPUTED_LABEL = "another memory disagrees; not settled yet"


def _provisional(row: RecordRow) -> str:
    labels = [label for tag, label in ((PROVISIONAL_TAG, PROVISIONAL_LABEL), (DISPUTED_TAG, DISPUTED_LABEL))
              if tag in row.tags]
    return "".join(f"; {label}" for label in labels)


def _require_choice(value: object, choices: tuple[str, ...], name: str) -> None:
    if value not in choices:
        raise MemoryInputError(f"Unknown {name} {value!r}; use one of: {', '.join(choices)}.")


def _checked_body(text: object) -> str:
    """A memory's text, cleaned, or :class:`MemoryInputError` when it is empty, too long, or holds tool-call markup.

    Every path that saves a memory's words uses it, with :func:`_refuse_secrets` (review 2026-10-24, F-17).
    """

    body = _clean_text(text)
    if not body:
        raise MemoryInputError("Nothing to remember: the text is empty.")
    if len(body) > MAX_TEXT_CHARACTERS:
        raise MemoryInputError(
            f"The text is {len(body)} characters; the limit is {MAX_TEXT_CHARACTERS}. "
            "Split it into separate memories."
        )
    if _TOOL_CALL_MARKUP.search(body):
        raise MemoryInputError(
            "Not saved: the text contains tool-call markup such as </text> or <parameter>, which usually "
            "means the call was malformed. Send only the statement itself, with kind and other options "
            "as separate arguments."
        )
    return body


def _refuse_secrets(body: str, subjects: Sequence[str], tags: Sequence[str]) -> None:
    findings = find_secrets("\n".join([body, *subjects, *tags]))
    if findings:
        kinds = ", ".join(sorted({finding.kind for finding in findings}))
        raise MemoryInputError(
            f"Not saved: this looks like it contains a secret ({kinds}). KnowItAll2 never stores secrets. "
            "Save where the credential is kept instead, for example: "
            "'The vCenter admin password is in Vaultwarden item \"vcenter-admin\".'"
        )


def _clean_text(value: object) -> str:
    text = unicodedata.normalize("NFC", str(value or ""))
    cleaned: list[str] = []
    for line in text.strip().splitlines():
        compact = " ".join(line.split())
        if compact or (cleaned and cleaned[-1]):
            cleaned.append(compact)
    return "\n".join(cleaned).strip()


def _clean_labels(values: Iterable[str], field: str) -> list[str]:
    if isinstance(values, str):
        values = [values]
    seen: set[str] = set()
    labels: list[str] = []
    for value in values:
        label = " ".join(str(value).split())
        if not label:
            continue
        if len(label) > MAX_LABEL_CHARACTERS:
            raise MemoryInputError(f"Each of the {field} must be at most {MAX_LABEL_CHARACTERS} characters.")
        if label.casefold() not in seen:
            seen.add(label.casefold())
            labels.append(label)
    if len(labels) > MAX_LABELS:
        raise MemoryInputError(f"Use at most {MAX_LABELS} {field}.")
    return labels


def _content_hash(text: str, scope: str, project_id: str | None) -> str:
    normalized = " ".join(unicodedata.normalize("NFKC", text).casefold().split()).rstrip(".!")
    return hashlib.sha256(f"{scope}|{project_id or ''}|{normalized}".encode("utf-8")).hexdigest()


def _score(row: RecordRow, rank: float, project_id: str | None, now: datetime | None = None) -> float:
    score = -rank
    if project_id is not None and row.project_id == project_id:
        score *= 1.3
    if row.kind == "rule":
        score *= 1.2
    score *= _VERIFICATION_BOOST[VERIFICATION_STRENGTH[row.verification]]
    if DISPUTED_TAG in row.tags:
        score *= DISPUTED_WEIGHT
    return score * (_freshness(row, now) if now is not None else 1.0)


def _wrong_reason(wrong: str | None) -> str | None:
    """The replaced memory's reason, when the correction quoted what was wrong in it."""

    return f"Corrected; wrong: \"{_shorten(wrong, 200)}\"" if wrong else None


# How much less a disputed memory counts in recall's order.
DISPUTED_WEIGHT = 0.8


def _freshness(row: RecordRow, now: datetime) -> float:
    """1.0 for memories confirmed in the last 90 days, easing to 0.6 over the following year.

    The user's rules do not decay. Everything else the user said does, like any memory, unless they say it again:
    what the user said once is context, not law (the user, 2026-12-15: "My words and decisions are not often
    correct, and at times we discuss and change the method or the decision").
    """

    if row.verification == "user_stated" and row.kind == "rule":
        return 1.0
    confirmed = _stored_moment(row.confirmed_at or row.created_at)   # an edit is no confirmation (F3)
    if confirmed is None:
        return 1.0
    age = (now - confirmed).days
    if age <= FRESH_DAYS:
        return 1.0
    return max(FRESHNESS_FLOOR, 1.0 - (age - FRESH_DAYS) / 365 * (1.0 - FRESHNESS_FLOOR))


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _stored_moment(value: str | None) -> datetime | None:
    """A time as stored on a memory, in UTC: one written without a zone is taken as UTC; None when unreadable.
    The store writes UTC times; this keeps ranking working on one that is not."""

    try:
        moment = _parse_time(value) if value else None
    except (TypeError, ValueError):
        return None
    if moment is not None and moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def evidence_time(value: str | None, now: str) -> str | None:
    """``value`` (a time as a chat log writes it) as the store writes times, no later than ``now``; None when it
    is not a time."""

    if not value:
        return None
    try:
        moment = _parse_time(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return min(moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), now)


def _scope_label(row: RecordRow, project: ProjectIdentity | None) -> str:
    if row.scope != "project":
        return "global"
    if project is not None and row.project_id == project.id:
        return "this project"
    return f"project {row.project_name or row.project_id}"


def _provenance(row: RecordRow) -> str:
    # When the memory was first saved and when its label was last confirmed are shown apart when they differ,
    # neither as the date of the source shown, which may be either's (F3).
    date = row.created_at[:10]
    if row.confirmed_at and row.confirmed_at[:10] != date:
        date = f"first saved {date}, last confirmed {row.confirmed_at[:10]}"
    via = f" via {row.source_agent}" if row.source_agent else ""
    if row.source_session:
        via += f" from session {row.source_session[:8]}"
    if row.verification == "user_stated":
        return f"stated by the user{via}{';' if ',' in date else ','} {date}{_provisional(row)}"
    return f"{row.verification}{via}{';' if ',' in date else ','} {date}{_provisional(row)}"


def _contains(tokens: Sequence[str], phrase: tuple[str, ...]) -> bool:
    """Whether ``phrase`` appears in ``tokens`` as whole words, in order."""

    width = len(phrase)
    return any(tuple(tokens[index:index + width]) == phrase for index in range(len(tokens) - width + 1))


def _system_phrases(system: dict) -> list[tuple[str, ...]]:
    """A system's name and aliases as words, leaving out any too short or common to name it."""

    phrases: list[tuple[str, ...]] = []
    for name in [system["name"], *system["aliases"]]:
        phrase = tuple(_tokens(name))
        if phrase and len("".join(phrase)) >= 3 and not all(token in _STOPWORDS for token in phrase):
            if phrase not in phrases:
                phrases.append(phrase)
    return phrases


def _named_systems(query: str, systems: list[dict]) -> list[dict]:
    """The catalogued services, servers, devices and software a search names, by name or alias, as whole words.

    A phrase that is one system's name names that system, even when another has it as an alias; an alias two
    systems share names neither. Where names overlap ("Alpha Console" and "Alpha"), the longest one in the search
    names its system and the shorter one inside it does not."""

    infrastructure = [system for system in systems if system["kind"] in _INFRASTRUCTURE_KINDS]
    names: dict[tuple[str, ...], list[dict]] = {}
    aliases: dict[tuple[str, ...], list[dict]] = {}
    for system in infrastructure:
        phrases = _system_phrases(system)
        own = tuple(_tokens(system["name"]))
        for phrase in phrases:
            (names if phrase == own else aliases).setdefault(phrase, []).append(system)
    words = _tokens(query)
    spans: list[tuple[int, int, dict]] = []
    for phrase in {*names, *aliases}:
        owners = names.get(phrase) or aliases.get(phrase, [])
        if len(owners) != 1:
            continue   # shared, so it names no one system
        width = len(phrase)
        spans.extend((index, index + width, owners[0]) for index in range(len(words) - width + 1)
                     if tuple(words[index:index + width]) == phrase)
    kept = [span for span in spans
            if not any(other[0] <= span[0] and span[1] <= other[1] and other[1] - other[0] > span[1] - span[0]
                       for other in spans)]
    found: dict[str, dict] = {}
    for _, _, system in sorted(kept, key=lambda span: span[0]):
        found.setdefault(system["id"], system)
    return list(found.values())


def _confirmed_moment(row: RecordRow) -> float:
    """When a memory was last confirmed (or saved), as a number to sort by; 0 when the stored time is unreadable."""

    moment = _stored_moment(row.confirmed_at or row.created_at)
    return moment.timestamp() if moment is not None else 0.0


def _format_recall(
    query: str, records: list[RecordRow], project: ProjectIdentity | None, *,
    partial: Sequence[RecordRow] = (), unknown: Sequence[str] = (),
    ways: Sequence[tuple[str, str, RecordRow]] = (), also: Sequence[RecordRow] = (), show_versions: bool = False,
) -> str:
    missing = f"No memory mentions: {', '.join(unknown)}." if unknown else ""
    if not records and not partial and not ways:
        return "\n".join(part for part in (
            f'No memories match "{query}".', missing,
            "Try fewer keywords, or the name of the system, project, or tool.") if part)
    if records:
        noun = "memory" if len(records) == 1 else "memories"
        lines = [f'{len(records)} {noun} for "{query}":']
    elif partial:
        lines = [f'No memory matches all of "{query}".']
    else:
        lines = [f'No memories match "{query}".']
    added = {row.id: (name, facet) for name, facet, row in ways}
    answer = len(records) + len(partial) + len(ways)
    for index, row in enumerate([*records, *partial, *(row for _, _, row in ways), *also], 1):
        if partial and index == len(records) + 1:
            lines.append("Partial matches (they share only some of the keywords; check that they fit):")
        if ways and index == len(records) + len(partial) + 1:
            names = ", ".join(dict.fromkeys(name for name, _, _ in ways))
            lines.append(f"How to reach {names}, which the search names (how to reach it, and where its sign-in "
                         "is kept):")
        if index == answer + 1:
            lines.append("Other memories that share some of these keywords (check that they fit):")
        details = [row.kind]
        if index > len(records) + len(partial) and row.id in added:
            name, facet = added[row.id]
            details.insert(0, f"where the sign-in for {name} is kept" if facet == "signin" else f"how to reach {name}")
        if row.subjects:
            details.append("about " + ", ".join(row.subjects))
        details.append(_scope_label(row, project))
        details.append(_provenance(row))
        lines.append(f"{index}. [{row.id}] " + " | ".join(details))
        lines.extend("   " + part for part in row.text.splitlines())
        if show_versions:
            from .corrections import correction_version

            lines.append(f"   Correction version: {correction_version(row)}")
    if missing:
        lines.append(missing)
    return "\n".join(lines)


def _shorten(text: str, limit: int) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[: limit - 3].rstrip() + "..."
