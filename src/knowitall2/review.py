"""Questions about memories, settled by whoever can: KnowItAll2, then an agent, then the user.

KnowItAll2 queues a question when it must not decide on its own: when newer,
weaker evidence contradicts a memory, or when something the user stated looks
like a temporary status. It no longer asks whether something should be a rule
(0.10.5); such a question asked before is settled as a note.

Each question moves through stages:

1. ``review``: KnowItAll2's background run looks at it and settles it when the
   memories make the answer clear.
2. ``checking``: otherwise the next agent working on that project, or looking
   up one of those memories, is asked to check. The check is optional, quick,
   and look-only; an agent reports what it saw with the ``settle`` tool.
3. ``ask_user``: only a question about what the user said goes to the user, in
   plain English, with the details on request and a "Not sure" choice.
4. ``unresolved``: a disagreement about facts that no evidence settles stays
   open and disputed, but is not the user's to judge (the user is not the one
   who can check a system): nothing is changed, it is listed with what is being
   looked into, and it ends when either memory is retired or replaced.

Rules and statements the user made go straight to the user: nothing but the
user's own word may change them; making something a rule is always the
user's. An answer from the user carries full authority. Agents are also asked to find missing information about a system
(``find_out`` tasks), reported the same way.

A question is about its memories as they are: once one of them is retired or replaced, the question no longer
applies and is closed (``close_stale``), wherever it had got to. Silence is never an answer: a question no one
answers stays open (2026-11-15: six of seven questions waiting for the user had already been settled by other
means, and questions no one answered were closed as answered after 30 days).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Sequence

from . import journal
from .secrets import redact
from .memory import (
    DISPUTED_TAG, QUESTION_CHECK_DAYS, QUESTION_REVIEW_DAYS, VERIFICATION_STRENGTH, Memory, MemoryInputError,
    confirmation_after, is_users_choice,
)
from .store import RecordRow, Store
from .question_schema import check_question

if TYPE_CHECKING:
    from .corrections import Correction

UNCONFIRMED_RULE_PREFIX = "Possible rule, not confirmed by the user: "
LIST_LIMIT = 5
STAGES = ("review", "checking", "ask_user", "unresolved")
# Every open question is read: unanswered questions stay open, so a fixed window could hide newer ones.
OPEN_LIMIT = 1_000_000
STALE_ANSWER = "memories had already changed"
# How an agent's report that it could not tell is recorded; such a report means the evidence does not settle it.
COULD_NOT_TELL = "could not tell"
# A question reaches a chat only when it is about that chat's project: at most this many at once, and in at most
# this many chats; the rest wait in the app (the user, 2026-10-11: "a question or two, if they are relevant to that
# chat", never in every chat).
CHAT_QUESTIONS = 2
QUESTION_CHAT_OFFERS = 2
_OFFERED = "question_offered:"
# Checks and requests end by age only: an offer is counted each time a briefing or search shows one, not each time
# an agent looks.
CHECK_DAYS = QUESTION_CHECK_DAYS
FIND_OUT_DAYS = 30
# A question KnowItAll2 has not reviewed within this time (learning off, no engine) goes to the user.
REVIEW_DAYS = QUESTION_REVIEW_DAYS

OPTIONS = {
    "conflict": [
        {"key": "use_new", "label": "The newer one is right; it replaces the older one"},
        {"key": "keep_mine", "label": "The older one is still right; drop the newer one"},
        {"key": "keep_both", "label": "They don't conflict; keep both as they are"},
    ],
    "confirm_rule": [
        {"key": "make_rule", "label": "Yes, make it one of my rules"},
        {"key": "keep_note", "label": "No; keep it only as a note"},
        {"key": "forget", "label": "No; forget it"},
    ],
    "still_true": [
        {"key": "keep", "label": "Still true; keep it"},
        {"key": "forget", "label": "No longer true; forget it"},
    ],
}
PLAIN_LABELS = {
    "conflict": {"use_new": "The newer one is right", "keep_mine": "The older one is right",
                 "keep_both": "Both are right"},
    "confirm_rule": {"make_rule": "Yes, agents should always do this", "keep_note": "No, it only applied to that work",
                     "forget": "No, forget it"},
    "still_true": {"keep": "Yes, it's still true", "forget": "No, not anymore"},
}
# What "Not sure" means for each kind of question: the choice that changes nothing.
NOT_SURE = {"conflict": "keep_both", "confirm_rule": "keep_note", "still_true": "keep"}
_VERIFICATION_WORDS = {"user_stated": "stated by the user", "observed": "seen in tool output", "unverified": "a guess"}


def ask_conflict(memory: Memory, older: RecordRow, newer: RecordRow) -> bool:
    """Newer, weaker evidence disagrees with a memory; find out which is right.

    Until it is settled, the side the evidence does not favour is marked disputed: shown with a warning and
    ranked lower, so an agent relying on it is warned when it matters (2026-10-13: 20 such checks waited for an
    agent, and none came). The user's own choices are not marked: only the user settles those.
    """

    # Settlement may have just confirmed a provisional row. Never write
    # tags back from the pre-confirmation snapshot, or reopen a stale pair.
    older, newer = memory.store.get(older.id), memory.store.get(newer.id)
    if (not older or not newer or older.id == newer.id
            or older.status != "active" or newer.status != "active"):
        return False
    said = "You said" if older.verification == "user_stated" else f"KnowItAll2 has ({older.verification})"
    # Each side in full: either answer retires one of them whole, so the user sees all of what goes.
    prompt = (
        f'{said}: "{_whole(older.text)}" [{older.id}]. A later session suggests: '
        f'"{_whole(newer.text)}" [{newer.id}]. Which is right now?'
    )
    asked = _ask(memory, "conflict", prompt, [older.id, newer.id])
    if asked and not (is_users_choice(older) or is_users_choice(newer)):
        weaker = newer if _evidence_choice(older, newer) == "keep_mine" else older
        if DISPUTED_TAG not in weaker.tags:
            memory.store.set_tags(weaker.id, [*weaker.tags, DISPUTED_TAG], now=memory.now())
    return asked


def _evidence_choice(older: RecordRow, newer: RecordRow) -> str:
    """How the evidence settles a disagreement: the better-verified memory, or, verified alike, the newer one."""

    if VERIFICATION_STRENGTH[older.verification] > VERIFICATION_STRENGTH[newer.verification]:
        return "keep_mine"
    return "use_new"


def ask_rule(memory: Memory, note: RecordRow) -> bool:
    rule = note.text.removeprefix(UNCONFIRMED_RULE_PREFIX)
    prompt = f'This sounded like one of your rules: "{_short(rule)}" [{note.id}]. Should it be a rule?'
    return _ask(memory, "confirm_rule", prompt, [note.id])


def ask_still_true(memory: Memory, stated: RecordRow) -> bool:
    """Something the user said looks like a temporary status; only the user may retire it."""

    prompt = f'You said: "{_short(stated.text)}" [{stated.id}]. It looks like a temporary status. Is it still true?'
    return _ask(memory, "still_true", prompt, [stated.id])


def ask_to_forget(memory: Memory, stated: RecordRow, *, reason: str | None) -> str:
    """An agent asked to forget something the user said; only the user may. Returns the question's id.

    When a "still true?" question about it is already open, the user answers that one.
    """

    who = f"An agent ({memory.agent})" if memory.agent else "An agent"
    asked = f'{who} asked to forget it: "{_short(reason, 200)}".' if reason else f"{who} asked to forget it."
    prompt = f'You said: "{_short(stated.text)}" [{stated.id}]. {asked} Is it still true?'
    with memory.store.transaction():
        _ask(memory, "still_true", prompt, [stated.id], reason=asked)
        question = open_question(memory.store, "still_true", [stated.id])
    assert question is not None
    return question["id"]


def open_question(store: Store, kind: str, record_ids: Sequence[str]) -> dict[str, Any] | None:
    """The open question of this kind about exactly these memories, if there is one."""

    wanted = sorted(record_ids)
    return next((question for question in store.open_questions(limit=OPEN_LIMIT)
                 if question["kind"] == kind and sorted(question["record_ids"]) == wanted), None)


def is_stale(store: Store, question: dict[str, Any]) -> bool:
    """Whether a question no longer applies: one of its memories is gone, retired, or replaced."""

    return any(record is None or record.status != "active"
               for record in (store.get(record_id) for record_id in question["record_ids"]))


def needs_user(store: Store, question: dict[str, Any]) -> bool:
    """Whether only the user can settle a question: one about something the user said.

    A rule or "still true?" question is always about the user's own words. A disagreement is the user's when
    either side is what the user said; a disagreement between agents' findings is about a system, which an agent
    can check and the user usually cannot, so it never becomes the user's because no one checked it.
    """

    if question["kind"] != "conflict":
        return True
    records = [store.get(record_id) for record_id in question["record_ids"]]
    return any(record is not None and record.verification == "user_stated" for record in records)


def close_stale(memory: Memory) -> int:
    """Close every open question whose memories changed, and every check whose question is closed; how many
    questions. Needs no model, so it runs whether or not learning can."""

    store = memory.store
    closed = 0
    for question in store.open_questions(limit=OPEN_LIMIT):
        if not is_stale(store, question):
            continue
        with store.transaction():
            if _live(memory, question["id"]) is None:
                closed += 1
    for task in store.tasks(status="open", kind="check"):
        question = store.question(task["question_id"] or "")
        if question is None or question["status"] != "open":
            store.update_task(task["id"], status="done", now=memory.now())
    return closed


def reconcile(memory: Memory) -> dict[str, int]:
    """Bring every open question in line with what it is about, with no model: closed when its memories changed;
    unresolved when it was handed to the user although it is about facts only (as before 2026-11-15)."""

    counts = {"no longer needed": close_stale(memory), "unresolved": 0}
    store = memory.store
    for question in store.open_questions(limit=OPEN_LIMIT):
        if stage(store, question["id"]) == "ask_user" and not needs_user(store, question):
            if leave_unresolved(memory, question["id"],
                                finding="About a system, not about what you said: left for evidence."):
                counts["unresolved"] += 1
    return {name: count for name, count in counts.items() if count}


def _live(memory: Memory, question_id: str) -> tuple[dict[str, Any], list[RecordRow]] | None:
    """The open question and its memories as they are now, read inside the caller's transaction; None, with the
    question and its checks closed, when it was answered meanwhile or its memories changed (a model's answer can
    arrive after a memory was retired)."""

    question = memory.store.question(question_id)
    if question is None or question["status"] != "open":
        _close_tasks(memory, question_id, "done")
        return None
    records = [memory.store.get(record_id) for record_id in question["record_ids"]]
    if any(record is None or record.status != "active" for record in records):
        memory.store.close_question(question_id, answer=STALE_ANSWER, now=memory.now())
        _close_tasks(memory, question_id, "done")
        return None
    return question, records  # type: ignore[return-value]


def stage(store: Store, question_id: str) -> str:
    row = store.question_stage(question_id)
    return row["stage"] if row else "review"


def for_user(store: Store, *, limit: int = 100, now: datetime | None = None) -> list[dict[str, Any]]:
    """The open questions only the user can settle now, with their plain wording."""

    moment = now or datetime.now(timezone.utc)
    waiting = []
    for question in store.open_questions(limit=OPEN_LIMIT):
        row = store.question_stage(question["id"])
        current = row["stage"] if row else "review"
        if current not in ("review", "checking", "ask_user") or is_stale(store, question):
            continue
        created = _parse(question["created_at"])
        # A question about what the user said that no review settled in a few days, or no agent checked within a
        # week after that, is the user's, whether or not a learning run comes to hand it over. A disagreement about
        # facts waits for evidence instead: the user cannot check a system for an agent.
        overdue = (current == "review" and created < moment - timedelta(days=REVIEW_DAYS)) or (
            current == "checking" and created < moment - timedelta(days=REVIEW_DAYS + CHECK_DAYS))
        if (current == "ask_user" or overdue) and needs_user(store, question):
            waiting.append({**with_plain(question, row, store), "stage": current})
    return waiting[:limit]


def question_project(store: Store, question: dict[str, Any]) -> str | None:
    """The project a question is about: its memories' own, or the one of the chat they were learned in."""

    for record_id in question["record_ids"]:
        record = store.get(record_id)
        if record is not None and record.project_id:
            return record.project_id
    return _learned_in(store, list(question["record_ids"]))


def times_offered(store: Store, question_id: str) -> int:
    try:
        return int(store.get_meta(_OFFERED + question_id) or 0)
    except ValueError:
        return 0


def for_chat(store: Store, project_id: str | None, *, now: datetime | None = None,
             offers: int = QUESTION_CHAT_OFFERS) -> list[dict[str, Any]]:
    """The user's questions a chat in this project may raise: about its memories, and not yet raised in
    ``offers`` chats. None outside a project."""

    if not project_id:
        return []
    return [question for question in for_user(store, now=now)
            if times_offered(store, question["id"]) < offers and question_project(store, question) == project_id
            ][:CHAT_QUESTIONS]


def offer_in_chat(store: Store, questions: Sequence[dict[str, Any]]) -> None:
    """Count a chat that was told about these questions."""

    for question in questions:
        store.set_meta(_OFFERED + question["id"], str(times_offered(store, question["id"]) + 1))


def expire_unanswered(memory: Memory) -> int:
    """Settle any "Should it be a rule?" question asked before 0.10.5 as a note; how many.

    Other questions no one answered stay open: until 2026-11-15 they were closed after 30 days as if answered, which
    also took away the warning that their memories disagree, though nothing had been settled."""

    closed = 0
    for question in memory.store.open_questions(limit=OPEN_LIMIT):
        if question["kind"] == "confirm_rule":
            closed += _keep_as_note(memory, question)
    return closed


# 0.10.5 stopped asking whether something should be a rule (the user, 2026-10-11: a single statement in a chat is
# not a rule); a question asked before it is settled as "Not sure" would: the memory stays an ordinary note.
_RULE_QUESTIONS_RETIRED = "KnowItAll2 no longer asks whether something should be a rule; it stays a note."


def _keep_as_note(memory: Memory, question: dict[str, Any]) -> bool:
    now = memory.now()
    with memory.store.transaction():
        if not memory.store.close_question(question["id"], answer="keep_note (settled by KnowItAll2)", now=now):
            return False
        _close_tasks(memory, question["id"], "done")
        notes = " ".join(f"[{record_id}]" for record_id in question["record_ids"])
        journal.record(
            memory.store, "settle", f"Kept the possible rule {notes} as a note. {_RULE_QUESTIONS_RETIRED}",
            outcome="keep_note", agent="KnowItAll2", record_ids=question["record_ids"],
            details={"question": question["id"], "evidence": _RULE_QUESTIONS_RETIRED}, at=now,
        )
    return True


def in_progress(store: Store, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Open questions KnowItAll2 or an agent is still looking into."""

    user = {item["id"] for item in for_user(store, now=now)}
    found = []
    for question in store.open_questions(limit=OPEN_LIMIT):
        if question["id"] in user or is_stale(store, question):
            continue
        row = store.question_stage(question["id"])
        item = with_plain(question, row, store)
        item["stage"] = row["stage"] if row else "review"
        item["tasks"] = store.tasks(question_id=question["id"])
        found.append(item)
    return found


def with_plain(question: dict[str, Any], row: dict[str, Any] | None, store: Store | None = None) -> dict[str, Any]:
    labels = {**PLAIN_LABELS.get(question["kind"], {}), **((row or {}).get("labels") or {})}
    return {
        **question,
        "plain": (row or {}).get("plain") or (plain_fallback(store, question) if store else question["prompt"]),
        "labels": [{"key": option["key"], "label": labels.get(option["key"], option["label"])}
                   for option in question["options"]],
        "not_sure": NOT_SURE.get(question["kind"]),
        "reason": (row or {}).get("reason"),
        "findings": (row or {}).get("findings") or [],
        "context": question_context(store, question["record_ids"]) if store else "",
    }


_AGENT_WORDS = {"codex": "a Codex chat", "claude-code": "a Claude Code chat"}


def question_context(store: Store, record_ids: Sequence[str]) -> str:
    """Where a question's memory came from, in words: which agent's chat, which project, and when.

    Without it a question can be impossible to answer: the user has many chats in many projects.
    """

    for record_id in record_ids:
        record = store.get(record_id)
        if record is None:
            continue
        agent, project = store.candidate_origin(record_id)
        project = record.project_name or project
        who = _AGENT_WORDS.get(agent or "", "a chat" if record.source_session else "")
        if not who and not project:
            continue
        where = f" in project {project}" if project else ""
        return f"From {who or 'KnowItAll2'}{where}, {record.created_at[:10]}."
    return ""


def plain_fallback(store: Store, question: dict[str, Any]) -> str:
    """A plain line for a question the background review has not reworded yet, from the memories' own summaries."""

    notes = store.notes_for(question["record_ids"])
    records = [store.get(record_id) for record_id in question["record_ids"]]
    systems = [note["system_name"] for note in notes.values() if note.get("system_name")]
    about = f" about {systems[0]}" if systems else ""

    def said(index: int) -> str:
        record = records[index] if index < len(records) else None
        headline = (notes.get(record.id) or {}).get("headline") if record else None
        text = headline or (record.text.removeprefix(UNCONFIRMED_RULE_PREFIX) if record else "")
        return _short(text, 140)

    if question["kind"] == "conflict" and len(records) == 2:
        if records[0] is not None and records[0].verification == "user_stated":
            return f'You said "{said(0)}", but a later note says "{said(1)}". Which is right?'
        return f'Two notes{about} disagree: "{said(0)}" and, later, "{said(1)}". Which is right?'
    if question["kind"] == "confirm_rule":
        return f'While working, an agent treated this as one of your rules: "{said(0)}". Is it?'
    if question["kind"] == "still_true":
        return f'You said: "{said(0)}". Is that still true?'
    return question["prompt"]


def list_questions(memory: Memory, *, limit: int = LIST_LIMIT, how_to_answer: str | None = None,
                   chat_project: str | None = None, in_chat: bool = False) -> str:
    """The questions waiting for the user, in plain words, for the user (the command line) or for an agent to
    show the user (``in_chat``: only those about the chat's project, ``chat_project``, at most two)."""

    moment = _parse(memory.now())
    if in_chat:
        # The briefing that told the chat about them already counted it as one of their chats.
        questions = for_chat(memory.store, chat_project, now=moment, offers=QUESTION_CHAT_OFFERS + 1)
        if not questions:
            return "KnowItAll2 has no questions about this project's memories for the user."
    else:
        questions = for_user(memory.store, now=moment)
        if not questions:
            return "KnowItAll2 has no questions for the user."
    guidance = how_to_answer or (
        "Before asking the user, look into each question yourself: recall its memories and check the files they "
        "name. Then tell the user what you found and the answer you recommend, and record each choice with the "
        "answer tool once the user makes it. Ask them once, at a natural point in this chat; if the user does not "
        "answer, let them be.")
    about = " about this project's memories" if in_chat else ""
    lines = [f"KnowItAll2 has {len(questions)} question(s){about} for the user. {guidance}"]
    for question in questions[:limit]:
        lines.append(f"[{question['id']}] {question['plain']}")
        if question["kind"] == "conflict":
            # Either answer retires one of them whole: each is shown in full, not as its summary.
            for label, record_id in zip(("Older", "Newer"), question["record_ids"]):
                record = memory.store.get(record_id)
                if record is not None:
                    lines.append(f"   {label} [{record.id}]: {_whole(record.text)}")
        if question.get("context"):
            lines.append(f"   ({question['context']} Tell the user this, so they know what it is about.)")
        lines.extend(f"   Found: {finding}" for finding in question.get("findings") or [])
        if question.get("stage") == "review" and not question.get("findings"):
            # Overdue before any review reached it (learning off, no engine, or a run that never got to it).
            lines.append("   (No one has looked into this one yet.)")
        lines.extend(f"   - {option['key']}: {option['label']}" for option in question["labels"])
        if question["not_sure"]:
            lines.append("   (If the user is not sure: not_sure.)")
    if len(questions) > limit:
        lines.append(f"(+{len(questions) - limit} more after these are answered.)")
    return "\n".join(lines)


def answer(memory: Memory, question_id: str, choice: str) -> str:
    """Apply the user's choice. The choice is the user's own word, so it carries full authority.

    The question and its memories are read again once no one else can write,
    so two answers given at once never both apply.
    """

    # "Not sure" (the app's button, or an agent passing it on) closes the question as its NOT_SURE choice, but
    # vouches for nothing, so it dates nothing (F3).
    vouched = choice != "not_sure"
    question = _still_open(memory, question_id)
    choice = choice if vouched else NOT_SURE.get(question["kind"], "")
    _check_choice(question, choice)
    with memory.store.transaction():
        question = _still_open(memory, question_id)
        _check_choice(question, choice)
        records = [memory.store.get(record_id) for record_id in question["record_ids"]]
        if any(record is None or record.status != "active" for record in records):
            _close(memory, question["id"], f"{choice} (memories had already changed)")
            _close_tasks(memory, question["id"], "done")
            return (f"[{question['id']}] no longer applies: its memories changed since it was asked. "
                    "Nothing else was done.")
        outcome = _apply(memory, question, records, choice, vouched=vouched)
        _close_tasks(memory, question["id"], "done")
        memory.record_event(
            "answer", outcome, outcome=choice, record_ids=question["record_ids"],
            details={"question": question["id"], "kind": question["kind"], "prompt": question["prompt"]},
        )
    return f"Answered [{question['id']}]: {outcome}"


def settle(memory: Memory, question: dict[str, Any], choice: str, *, by: str, evidence: str,
           refusal: list[str] | None = None) -> str | None:
    """Apply a decision KnowItAll2 or an agent is sure of; None when only the user may make it.

    Conflicts are settled this way, and possible rules that need no one's answer: one that repeats or
    contradicts the user's own rule is forgotten, and a one-off kept as a note. Never by replacing or retiring
    something the user said, and never by making a rule. The question and its memories are read again once
    no one else can write, since what the caller saw may have changed: the user may have answered, or
    confirmed one of the memories, in the meantime. Everything settled can be undone with restore.

    Either answer retires one memory whole, so it goes only when the one kept says all it says but the detail
    they disagree on: the correction rule (``Memory.may_supersede_checked``) for "use the newer", and the same
    rule with the roles swapped for "keep mine". When a rule refuses,
    ``refusal``, if given, gets why (``Memory.DROPS_DETAILS`` when the kept one would leave details out).
    """

    if question["kind"] == "confirm_rule" and choice in ("keep_note", "forget"):
        return _settle_possible_rule(memory, question, choice, by=by, evidence=evidence)
    if question["kind"] != "conflict" or choice not in ("use_new", "keep_mine", "keep_both"):
        return None
    now = memory.now()
    note = " ".join(f"settled by {by}: {redact(evidence)}".split())[:200]
    checked = by != "KnowItAll2" and bool(evidence.strip())
    with memory.store.transaction():
        current = memory.store.question(question["id"])
        if current is None or current["status"] != "open":
            return f"[{question['id']}] was already answered; nothing was changed."
        _check_question(current)
        if current["kind"] != "conflict":
            return None  # the question changed kind since it was offered
        records = [memory.store.get(record_id) for record_id in current["record_ids"]]
        if any(record is None or record.status != "active" for record in records):
            _close(memory, current["id"], "memories had already changed")
            _close_tasks(memory, current["id"], "done")
            return f"[{current['id']}] no longer applies: its memories had already changed; nothing was changed."
        older, newer = records
        actor = "maintenance" if by == "KnowItAll2" else "agent"
        if choice == "keep_mine" and newer.verification == "user_stated":
            return None
        if choice == "use_new":
            if older.verification == "user_stated" and not checked:
                return None
            # An agent's checked report counts as an observation: it may replace what the user said about a
            # system, never the user's decisions, preferences or rules, the line forget and remember draw too
            # (review 2026-10-24, F-02).
            verification = "observed" if checked and newer.verification == "unverified" else newer.verification
            allowed, why = memory.may_supersede_checked(older, newer, actor=actor, operation="settle",
                                                        verification=verification)
            if not allowed:
                if refusal is not None:
                    refusal.append(why)
                return None
            # A check made now confirms the newer memory, raising an unverified one, dating it either way (F3). The
            # settle tool asks for what this session showed, so its report is dated when it is made.
            held, confirmed = confirmation_after(newer, "observed" if checked else None, now)
            memory.store.set_confirmation(newer.id, verification=held, confirmed_at=confirmed, now=now)
            if memory.supersede_checked(older.id, newer.id, actor=actor, operation="settle", reason=note) != memory.ALLOWED:
                return None
            outcome = f"[{newer.id}] is right and replaces [{older.id}]."
        elif choice == "keep_mine":
            verification = "observed" if checked and older.verification == "unverified" else older.verification
            # The newer memory may hold claims the older lacks besides the one they disagree on: it is retired
            # only when the older says everything else it says, as if the older corrected it.
            allowed, why = memory.may_supersede_checked(newer, older, actor=actor, operation="settle",
                                                        verification=verification)
            if not allowed:
                if refusal is not None:
                    refusal.append(why)
                return None
            if memory.retire_checked(newer.id, actor=actor, reason=note) != memory.ALLOWED:
                return None
            # Only a check made now confirms the older memory; a judgment without one dates nothing (F3).
            held, confirmed = confirmation_after(older, "observed" if checked else None, now)
            memory.store.set_confirmation(older.id, verification=held, confirmed_at=confirmed, now=now)
            outcome = f"[{older.id}] is still right; retired [{newer.id}]."
        else:
            # "Both hold" says nothing new of either's details, so neither label rises; a check made now dates
            # each it is as strong as, and a judgment without one dates neither (F3).
            for record in (older, newer):
                held, confirmed = confirmation_after(record, "observed" if checked else None, now, raise_label=False)
                memory.store.set_confirmation(record.id, verification=held, confirmed_at=confirmed, now=now)
            outcome = f"Kept both [{older.id}] and [{newer.id}]; they do not conflict."
        _close(memory, current["id"], f"{choice} (settled by {by})")
        _close_tasks(memory, current["id"], "done")
        journal.record(
            memory.store, "settle", f"{outcome} {evidence}".strip(), outcome=choice, agent=by,
            record_ids=current["record_ids"], details={"question": current["id"], "evidence": evidence}, at=now,
        )
    return outcome


def _settle_possible_rule(memory: Memory, question: dict[str, Any], choice: str, *, by: str, evidence: str) -> str | None:
    """Keep a guessed rule as a note, or forget it, without asking the user (never a rule, never their words)."""

    now = memory.now()
    note = " ".join(f"settled by {by}: {redact(evidence)}".split())[:200]
    with memory.store.transaction():
        current = memory.store.question(question["id"])
        if current is None or current["status"] != "open":
            return f"[{question['id']}] was already answered; nothing was changed."
        record = memory.store.get(current["record_ids"][0]) if current["record_ids"] else None
        if record is None or record.status != "active":
            _close(memory, current["id"], "memories had already changed")
            _close_tasks(memory, current["id"], "done")
            return f"[{current['id']}] no longer applies: its memories had already changed; nothing was changed."
        if record.verification == "user_stated":
            return None
        if choice == "forget":
            if memory.retire_checked(record.id, actor="maintenance" if by == "KnowItAll2" else "agent",
                                     reason=note) != memory.ALLOWED:
                return None
            outcome = f"Forgot the possible rule [{record.id}]."
        else:
            outcome = f"Kept the possible rule [{record.id}] as a note."
        _close(memory, current["id"], f"{choice} (settled by {by})")
        _close_tasks(memory, current["id"], "done")
        journal.record(
            memory.store, "settle", f"{outcome} {evidence}".strip(), outcome=choice, agent=by,
            record_ids=current["record_ids"], details={"question": current["id"], "evidence": evidence}, at=now,
        )
    return outcome


def _still_open(memory: Memory, question_id: str) -> dict[str, Any]:
    question = memory.store.question((question_id or "").strip().strip("[]"))
    if question is None:
        raise MemoryInputError(f"There is no question [{question_id}].")
    if question["status"] != "open":
        raise MemoryInputError(f"[{question['id']}] was already answered ({question['answer']}).")
    return question


def _close(memory: Memory, question_id: str, answer: str) -> None:
    """Close an open question; a question someone else answered meanwhile stops the whole change."""

    if not memory.store.close_question(question_id, answer=answer, now=memory.now()):
        raise MemoryInputError(f"[{question_id}] was already answered.")


def start_check(memory: Memory, question: dict[str, Any], records: list[RecordRow], *, plain: str | None,
                labels: dict[str, str] | None, reason: str | None) -> str | None:
    """Ask the next relevant agent to check a conflict; returns the task id, or None when the question no longer
    applies (closed). ``records`` are the memories as the caller saw them; they are read again, since a model's
    answer can arrive after one was retired."""

    task_id = "t-" + uuid.uuid4().hex[:8]
    now = memory.now()
    with memory.store.transaction():
        live = _live(memory, question["id"])
        if live is None:
            return None
        older, newer = live[1]
        prompt = (
            f'Two memories disagree. [{older.id}] says: "{_short(older.text, 200)}" [{newer.id}] says: '
            f'"{_short(newer.text, 200)}" If this session\'s work, or one quick look-only check, shows which is '
            f"right, call settle with task {task_id}, choice use_new (the second is right), keep_mine (the first is "
            "right), or keep_both (both hold), and what you saw. Otherwise ignore this; never change anything to "
            "find out."
        )
        project = older.project_id or newer.project_id or _learned_in(memory.store, [older.id, newer.id])
        memory.store.add_task(task_id=task_id, kind="check", question_id=question["id"], project_id=project,
                              prompt=prompt, now=now)
        memory.store.set_question_stage(question["id"], stage="checking", plain=plain, labels=labels, reason=reason,
                                        now=now)
        journal.record(memory.store, "task", "Asked the next agent to check which memory is right", outcome="check",
                       agent="KnowItAll2", project_id=project, record_ids=question["record_ids"],
                       details={"question": question["id"], "task": task_id}, at=now)
    return task_id


def ask_to_find_out(memory: Memory, system: dict[str, Any], facet: str, label: str, *, detail: str = "",
                    project_id: str | None = None) -> str:
    """Ask agents to find a missing part of a system's profile; returns the task id."""

    task_id = "t-" + uuid.uuid4().hex[:8]
    wanted = f"{label.lower()} for {system['name']}" + (f" ({detail})" if detail else "")
    prompt = (
        f"KnowItAll2 does not know {wanted}. If this session shows it, call settle with task {task_id} and what you "
        "found. Never report a password or key: say where it is kept instead."
    )
    now = memory.now()
    with memory.store.transaction():
        memory.store.add_task(task_id=task_id, kind="find_out", system_id=system["id"], project_id=project_id,
                              facet=facet, prompt=prompt, now=now)
        journal.record(memory.store, "task", f"Asked agents to find out {wanted}", outcome="find out",
                       agent=memory.agent, project_id=project_id, details={"task": task_id, "system": system["id"]},
                       at=now)
    return task_id


def ask_identity(memory: Memory, check: dict[str, Any], facet: str) -> str:
    """Ask agents whether two records of linked sources are one machine (``sources.checks``); returns the task id."""

    task_id = "t-" + uuid.uuid4().hex[:8]
    first, second = check["sides"]
    shown = ("shows these as one machine because their names match, without proof" if check.get("verify")
             else "shows these as separate machines, but they may be one")
    prompt = (
        f"KnowItAll2 {shown}: {first['name']} ({first['about']}) and "
        f"{second['name']} ({second['about']}). Why: {check['why'][:240]}. If you can check quickly without "
        "changing anything (for example the machine's MAC and IP address, or its serial number, read on it or in "
        f"its management tool), call settle with task {task_id}, choice same_machine or different_machines, and "
        "what you saw. Otherwise ignore it; nothing waits on it."
    )
    system_id = next((side["id"] for side in check["sides"] if memory.store.system(side["id"]) is not None), None)
    now = memory.now()
    with memory.store.transaction():
        memory.store.add_task(task_id=task_id, kind="same_machine", system_id=system_id, facet=facet,
                              prompt=prompt[:1200], now=now)
        journal.record(memory.store, "task", f"Asked agents whether {first['name']} and {second['name']} are one "
                       "machine", outcome="machine check", agent=memory.agent, details={"task": task_id}, at=now)
    return task_id


def ask_placement(memory: Memory, candidate: dict[str, Any], facet: str) -> str:
    """Ask agents whether software runs on a machine (``sources.placement``); returns the task id."""

    task_id = "t-" + uuid.uuid4().hex[:8]
    software, machine = candidate["software"], candidate["machine"]
    quote = candidate["quotes"][0] if candidate["quotes"] else ""
    prompt = (
        f"KnowItAll2's notes say {software['name']} ({software['kind']}) runs on the machine {machine['name']}: "
        f"\"{candidate['value'][:160]}\"" + (f", from a memory saying \"{quote[:160]}\"" if quote else "") + ". "
        "If you can check quickly without changing anything (for example its container, service or process on "
        f"that machine), call settle with task {task_id}, choice runs_on or does_not_run_on, and what you saw. "
        "Otherwise ignore it; nothing waits on it."
    )
    now = memory.now()
    with memory.store.transaction():
        memory.store.add_task(task_id=task_id, kind="runs_on", system_id=software["id"], facet=facet,
                              prompt=prompt[:1200], now=now)
        journal.record(memory.store, "task", f"Asked agents whether {software['name']} runs on {machine['name']}",
                       outcome="placement check", agent=memory.agent, details={"task": task_id}, at=now)
    return task_id


def escalate(memory: Memory, question_id: str, *, finding: str | None, reason: str | None = None,
             plain: str | None = None, labels: dict[str, str] | None = None) -> bool:
    """Hand a question to the user, with what was found so far; False when it no longer applies (closed)."""

    with memory.store.transaction():
        if _live(memory, question_id) is None:
            return False
        memory.store.set_question_stage(question_id, stage="ask_user", finding=finding, reason=reason, plain=plain,
                                        labels=labels, now=memory.now())
        _close_tasks(memory, question_id, "escalated")
    return True


def leave_unresolved(memory: Memory, question_id: str, *, finding: str | None) -> bool:
    """Keep a disagreement about facts open, with nothing changed, when no evidence settles it and it is not the
    user's to judge; False when it no longer applies (closed). Its memories stay disputed until either changes."""

    with memory.store.transaction():
        if _live(memory, question_id) is None:
            return False
        memory.store.set_question_stage(question_id, stage="unresolved", finding=finding, now=memory.now())
        _close_tasks(memory, question_id, "unresolved")
    return True


def _not_settled(memory: Memory, question: dict[str, Any], *, finding: str | None,
                 reason: str | None = None) -> str:
    """Route a question that nothing settled: to the user when it is about their words, else left unresolved.
    Which one, or "closed" when it no longer applies."""

    if needs_user(memory.store, question):
        return "escalated" if escalate(memory, question["id"], finding=finding, reason=reason) else "closed"
    return "unresolved" if leave_unresolved(memory, question["id"], finding=finding) else "closed"


def settle_task(memory: Memory, task_id: str, *, choice: str, found: str, certain: bool) -> str:
    """An agent's report on a check or a request (the ``settle`` tool)."""

    task = memory.store.task((task_id or "").strip().strip("[]"))
    if task is None or task["status"] != "open":
        raise MemoryInputError(f"There is no open KnowItAll2 task [{task_id}].")
    who = memory.agent or "an agent"
    found = " ".join(str(found or "").split())
    if task["kind"] == "same_machine":
        from .sources import checks

        return checks.settle(memory, task, choice=choice, found=redact(found)[:600], certain=certain)
    if task["kind"] == "runs_on":
        from .sources import placement

        return placement.settle(memory, task, choice=choice, found=redact(found)[:600], certain=certain)
    if task["kind"] == "find_out":
        return _found_out(memory, task, found[:600], certain)  # saved through remember, which refuses a secret
    # What an agent reports is kept as a finding, which every computer and the Questions screen show: any secret
    # in it is redacted before it is cut short (review 2026-10-24, F-16).
    found = redact(found)[:600]
    question = memory.store.question(task["question_id"] or "")
    if question is None or question["status"] != "open":
        memory.store.update_task(task["id"], status="done", now=memory.now())
        return "That question was already settled. Thanks."
    with memory.store.transaction():
        live = _live(memory, question["id"])
    if live is None:
        return "Those memories already changed, so nothing was needed. Thanks."
    if certain and found:
        refusal: list[str] = []
        outcome = settle(memory, question, choice, by=who, evidence=found, refusal=refusal)
        if outcome:
            return f"Settled: {outcome}"
        if refusal == [memory.DROPS_DETAILS]:
            # Not the user's to decide, even for what the user said about a system: the rules allowed the agent
            # this change but for the details it leaves out, so it may correct the disputed parts
            older, newer = question["record_ids"]
            kept, loser = (newer, older) if choice == "use_new" else (older, newer)
            if not leave_unresolved(memory, question["id"], finding=f"{who} checked: {found}"):
                return "Those memories already changed, so nothing was needed. Thanks."
            return (f"Thanks. [{kept}] does not replace [{loser}]: [{loser}] also says what [{kept}] leaves out, "
                    "so both stay as they are, with your finding. If exact verified edits can make the two memories "
                    f"agree in full, recall both versions and use correct on [{loser}] with conflict.task [{task['id']}] "
                    "and conflict.accepted_version.")
        routed = _not_settled(memory, question, finding=f"{who} checked: {found}",
                              reason="Only you can change something you said yourself.")
        if routed == "escalated":
            return "Thanks. This one involves the user's own words, so the user decides, with your finding."
        if routed == "unresolved":
            return "Thanks. That could not be applied, so both memories stay as they are, with your finding."
        return "Those memories already changed, so nothing was needed. Thanks."
    unsure = f"{who} {COULD_NOT_TELL}: {found}" if found else f"{who} {COULD_NOT_TELL}."
    if needs_user(memory.store, question):
        if escalate(memory, question["id"], finding=unsure):
            return "Thanks. The user will be asked, with your note."
        return "Those memories already changed, so nothing was needed. Thanks."
    # A disagreement about facts is not the user's to judge: the note is kept and the check stays open for an
    # agent whose work shows the answer.
    with memory.store.transaction():
        if _live(memory, question["id"]) is None:
            return "Those memories already changed, so nothing was needed. Thanks."
        memory.store.set_question_stage(question["id"], stage="checking", finding=unsure, now=memory.now())
        memory.store.update_task(task["id"], now=memory.now())   # tried just now: it rests before the next chat
    return "Thanks. Your note is kept; the check stays open for a session whose work shows the answer."


def settle_correction(memory: Memory, record_id: str, correction: Correction, *,
                      task_id: str, accepted_version: str) -> str:
    """Apply a confirmed scoped edit and close its associated conflict in one write."""
    from .corrections import apply_checked, correction_version

    by = memory.agent or "an agent"
    record_id = record_id.strip().strip("[]")
    with memory.store.transaction():
        task = memory.store.task(task_id.strip().strip("[]"))
        if (task is None or task["kind"] != "check" or not task["question_id"]
                or task["status"] not in ("open", "unresolved")):
            raise MemoryInputError("This task is no longer available for a scoped settlement.")
        live = _live(memory, task["question_id"])
        if live is None:
            return "Those memories already changed, so nothing was needed. Thanks."
        question, records = live
        _check_question(question)
        if question["kind"] != "conflict":
            raise MemoryInputError("This task no longer refers to a conflict.")
        older, newer = records
        if record_id not in (older.id, newer.id):
            raise MemoryInputError("This task does not refer to the memory you are correcting.")
        choice = "use_new" if record_id == older.id else "keep_mine"
        rejected, accepted = (older, newer) if choice == "use_new" else (newer, older)
        if accepted_version != correction_version(accepted):
            raise MemoryInputError("The accepted memory version changed. Look up both memories again with recall.")
        if choice == "keep_mine" and newer.verification == "user_stated":
            raise MemoryInputError("The newer memory is in the user's own words. The user decides.")
        record = apply_checked(memory, rejected.id, correction, accepted=accepted, question_id=question["id"])
        _close(memory, question["id"], f"{choice} (settled by {by})")
        _close_tasks(memory, question["id"], "done")
        if task["status"] == "unresolved":
            memory.store.update_task(task["id"], status="done", now=memory.now())
        outcome = f"Corrected [{rejected.id}] as [{record.id}] and kept the other details."
        finding = redact(" | ".join(" ".join(edit.evidence.split()) for edit in correction.edits))[:600]
        journal.record(
            memory.store, "settle", outcome, outcome=choice, agent=by,
            record_ids=[*question["record_ids"], record.id],
            details={"question": question["id"], "evidence": finding}, at=memory.now(),
        )
    return f"Settled: {outcome}"


# How long a request rests after a chat was shown it, whatever the chat works on. A new one was shown 30 times in
# its first five hours, and one about what a chat keeps searching came with every search (2026-12-23).
REQUEST_REST = timedelta(hours=4)
# How many times a machine or placement check is shown to chats whose work does not touch it. Those agents answered
# were answered within 25 showings; five others were each shown over 100 times in six days, in every briefing and
# under every search, and no agent answered one (2026-12-22). Past this only a search that finds one of its systems
# shows it, until it is given up by age; upkeep asks others meanwhile (``sources.checks``, ``sources.placement``).
BROAD_OFFERS = 25


def offer_tasks(store: Store, *, project_id: str | None, record_ids: Sequence[str] = (), limit: int = 1,
                now: str, broad: bool = True) -> list[dict[str, Any]]:
    """Open tasks to show an agent in this project, or looking at these memories, each counted as shown.

    Choosing and counting is one write, so chats that ask together are not all shown the same one, and a store that
    cannot be written raises instead of showing what would not be counted."""

    choice = {"project_id": project_id, "record_ids": record_ids, "limit": limit, "now": now, "broad": broad}
    if not choose_tasks(store, **choice):
        return []   # the usual case takes no write lock
    with store.transaction():
        return [task for task in choose_tasks(store, **choice) if store.offer_task(task, now=now)]


def choose_tasks(store: Store, *, project_id: str | None, record_ids: Sequence[str] = (), limit: int = 1,
                 now: str, broad: bool = True) -> list[dict[str, Any]]:
    """The open tasks :func:`offer_tasks` would show, counting nothing.

    ``broad`` off leaves out what fits any chat (a machine or placement check about nothing the chat touches): a
    search's answer carries only requests about what the search found."""

    wanted = set(record_ids)
    systems = {note["system_id"] for note in store.notes_for(list(wanted)).values() if note.get("system_id")}
    relevant_tasks = []
    spare: list[dict[str, Any]] = []
    for task in store.tasks(status="open"):
        relevant = project_id is not None and task["project_id"] == project_id
        question = store.question(task["question_id"] or "") if task["kind"] == "check" else None
        if task["kind"] == "check" and (question is None or question["status"] != "open" or is_stale(store, question)):
            continue   # closed, or no longer applies: the next upkeep closes it
        if task["kind"] == "check" and not relevant and wanted:
            relevant = bool(wanted.intersection(question["record_ids"]))
        if task["kind"] == "find_out" and not relevant:
            relevant = task["system_id"] in systems
        if task["kind"] in ("same_machine", "runs_on"):
            # A machine or placement check fits any agent who can look; it is offered only when nothing closer to
            # the work waits, and only so many times.
            # Either side counts: ``system_id`` holds one, the facet both (a fingerprint, then the two sides).
            if systems.intersection([task["system_id"], *str(task["facet"] or "").split("|")[1:]]):
                relevant_tasks.append(task)
            elif broad and task["offered"] < BROAD_OFFERS:
                spare.append(task)
            continue
        if relevant:
            relevant_tasks.append(task)
    # One close to the work that rests still waits, so nothing else takes its place. The least-shown first, then the
    # oldest: checks end by age now, so the oldest one would otherwise be the only one any chat ever saw.
    return sorted((task for task in relevant_tasks or spare if not _resting(task, now)),
                  key=lambda task: (task["offered"], task["created_at"], task["id"]))[:limit]


def _resting(task: dict[str, Any], now: str) -> bool:
    """Whether an open task was shown, or an agent could not settle it, less than ``REQUEST_REST`` ago.

    ``updated_at`` holds that time: while a task is open nothing else changes it but a project taking another's
    place (then it rests once more), and it reaches the user's other computers. A time further ahead than the rest
    is another computer's wrong clock, which must not silence the task."""

    if not task["offered"] and task["updated_at"] == task["created_at"]:
        return False   # new
    try:
        return abs(_parse(now) - _parse(task["updated_at"])) < REQUEST_REST
    except (TypeError, ValueError):
        return False


def expire_tasks(memory: Memory, *, now: datetime | None = None) -> dict[str, int]:
    """A week-old check that no agent's report settled is settled by the evidence where the evidence does, goes to
    the user when it is about what the user said, and otherwise stays unresolved; a month-old request no agent
    filled is given up. Offers do not end either: they count what was shown, not what an agent looked at."""

    moment = now or _parse(memory.now())
    counts = {"escalated": 0, "given up": 0}
    for task in memory.store.tasks(status="open"):
        age = moment - _parse(task["created_at"])
        if task["kind"] == "check" and age > timedelta(days=CHECK_DAYS):
            question = memory.store.question(task["question_id"] or "")
            if question is None or question["status"] != "open" or is_stale(memory.store, question):
                with memory.store.transaction():
                    _live(memory, task["question_id"] or "")
                    memory.store.update_task(task["id"], status="done", now=memory.now())
                counts["no longer needed"] = counts.get("no longer needed", 0) + 1
                continue
            settled = _settled_by_evidence(memory, task["question_id"])
            if settled == "settled":
                counts["settled by evidence"] = counts.get("settled by evidence", 0) + 1
                continue
            if settled == "unresolved":
                counts["unresolved"] = counts.get("unresolved", 0) + 1
                continue
            finding = (f"Shown to agents {task['offered']} times; none reported what settles it."
                       if task["offered"] else "No agent worked on it within a week.")
            routed = _not_settled(memory, question, finding=finding)
            key = routed if routed in ("escalated", "unresolved") else "no longer needed"
            counts[key] = counts.get(key, 0) + 1
        elif task["kind"] == "find_out" and age > timedelta(days=FIND_OUT_DAYS):
            memory.store.update_task(task["id"], status="given_up", now=memory.now())
            counts["given up"] += 1
    return counts


def _settled_by_evidence(memory: Memory, question_id: str) -> str | None:
    """Settle a disagreement no agent's report settled where the evidence does, quietly: the better-verified
    memory, or, of two observations, the later one. Not two guesses, nor a pair an agent looked at and could not
    tell apart: choosing between those would be a coin toss called a check. Never the
    user's own choice. "settled"; "unresolved" when the memory the evidence favours leaves out details of the
    other, so both stay with that finding until someone says the whole statement; None otherwise."""

    question = memory.store.question(question_id)
    if question is None or question["status"] != "open" or question["kind"] != "conflict":
        return None
    records = [memory.store.get(record_id) for record_id in question["record_ids"]]
    if len(records) != 2 or any(record is None or record.status != "active" for record in records):
        return None
    older, newer = records
    if is_users_choice(older) or is_users_choice(newer):
        return None
    row = memory.store.question_stage(question_id) or {}
    if any(COULD_NOT_TELL in finding for finding in row.get("findings") or []):
        return None   # an agent looked and could not tell: the ranking must not overrule what it saw
    if older.verification == newer.verification == "unverified":
        return None
    choice = _evidence_choice(older, newer)
    why = ("no agent's report settled it within a week; the better-verified memory stands" if choice == "keep_mine"
           else "no agent's report settled it within a week; the newer memory, verified at least as well, stands")
    refusal: list[str] = []
    done = settle(memory, question, choice, by="KnowItAll2", evidence=why, refusal=refusal)
    if done is None:
        if refusal == [memory.DROPS_DETAILS] and leave_unresolved(
                memory, question_id, finding="KnowItAll2 did not settle it by the evidence: the memory it favours "
                                             "leaves out details the other has, so both stay until someone saves "
                                             "the whole correct statement"):
            return "unresolved"
        return None
    _close_tasks(memory, question_id, "done")
    return "settled"


def _found_out(memory: Memory, task: dict[str, Any], found: str, certain: bool) -> str:
    from .catalog import FACET_KINDS

    if not found:
        return "Nothing was recorded; the request stays open for another session."
    system = memory.store.system(task["system_id"] or "")
    result = memory.remember(
        found, kind=FACET_KINDS.get(task["facet"] or "", "fact"), subjects=[system["name"]] if system else [],
        scope="global", source="observed" if certain else "inferred", detect_project=False,
    )
    now = memory.now()
    with memory.store.transaction():
        if system is not None:
            # A memory already known keeps its note, such as one the user wrote.
            memory.store.add_note(result.record.id, headline=_short(found, 120), system_id=system["id"],
                                  facet=task["facet"] or "other", written_by=memory.agent or "agent", now=now)
        memory.store.update_task(task["id"], status="done", result=result.record.id, now=now)
    return f"Saved [{result.record.id}]. Thanks."


def _close_tasks(memory: Memory, question_id: str, status: str) -> None:
    for task in memory.store.tasks(status="open", question_id=question_id):
        memory.store.update_task(task["id"], status=status, now=memory.now())


def _learned_in(store: Store, record_ids: list[str]) -> str | None:
    """The project of the session a memory was learned in, from the journal, when known."""

    for record_id in record_ids:
        for event in store.events(kinds=["candidate", "remember"], record_id=record_id, limit=5):
            if event["project_id"]:
                return event["project_id"]
    return None


def _check_question(question: dict) -> None:
    try:
        check_question(question["kind"], record_ids=question["record_ids"], options=question["options"])
    except ValueError as exc:
        raise MemoryInputError(f"Invalid saved question [{question['id']}]: {exc}.") from None


def _check_choice(question: dict, choice: str) -> None:
    _check_question(question)
    keys = [option["key"] for option in question["options"]]
    if choice not in keys:
        raise MemoryInputError(f"Unknown choice {choice!r}; use one of: {', '.join(keys)}.")


def _apply(memory: Memory, question: dict, records: list[RecordRow], choice: str, *, vouched: bool = True) -> str:
    now = memory.now()
    if question["kind"] == "conflict":
        older, newer = records
        if choice == "use_new":
            memory.store.set_verification(newer.id, "user_stated", now=now)
            memory.supersede_checked(older.id, newer.id, actor="user", operation="settle")
            outcome = f"[{newer.id}] is now your statement and replaces [{older.id}]."
        elif choice == "keep_mine":
            memory.retire_checked(newer.id, actor="user", reason="the user kept the older memory")
            memory.store.confirm(older.id, verification="user_stated", now=now)
            outcome = f"Kept [{older.id}]; retired [{newer.id}]."
        else:
            # "Both" says they do not conflict (they may describe different things or times), not that each is
            # true now, so each keeps its label and its date (F3).
            outcome = f"Kept both [{older.id}] and [{newer.id}] as they are."
    elif question["kind"] == "still_true":
        [stated] = records
        if choice == "keep":
            if vouched:
                memory.store.confirm(stated.id, verification="user_stated", now=now)
            outcome = f"Kept [{stated.id}]."
        else:
            memory.retire_checked(stated.id, actor="user", reason="the user said it is no longer true")
            outcome = f"Forgot [{stated.id}]."
    else:
        [note] = records
        if choice == "make_rule":
            rule = memory.promote_rule(note, note.text.removeprefix(UNCONFIRMED_RULE_PREFIX))
            outcome = f"Saved your rule [{rule.id}]; it replaces [{note.id}]."
        elif choice == "keep_note":
            outcome = f"Kept [{note.id}] as a note."
        else:
            memory.retire_checked(note.id, actor="user", reason="the user declined the proposed rule")
            outcome = f"Forgot [{note.id}]."
    _close(memory, question["id"], choice)
    return outcome


def _ask(memory: Memory, kind: str, prompt: str, record_ids: list[str], *, reason: str | None = None) -> bool:
    from .learning.state import load_settings

    question_id = "q-" + uuid.uuid4().hex[:8]
    added = memory.store.add_question(
        question_id=question_id, kind=kind, prompt=prompt, record_ids=record_ids,
        options=OPTIONS[kind], now=memory.now(),
    )
    if added:
        # Without learning there is no background review: a question about what the user said goes to the user
        # directly; a disagreement about facts stays unresolved, since the user cannot check a system for us.
        if load_settings().enabled:
            first = "review"
        else:
            question = {"kind": kind, "record_ids": record_ids}
            first = "ask_user" if needs_user(memory.store, question) else "unresolved"
        memory.store.set_question_stage(question_id, stage=first, reason=reason, now=memory.now())
        # Asked on the learner's or maintenance's behalf too, so this is always recorded.
        journal.record(
            memory.store, "question", prompt, outcome="asked", agent=memory.agent, record_ids=record_ids,
            details={"question": question_id, "kind": kind}, at=memory.now(),
        )
    return added


def describe_record(record: RecordRow) -> str:
    """How a memory was learned, in words, for the background review."""

    where = f" in project {record.project_name}" if record.project_name else ""
    via = f" via {record.source_agent}" if record.source_agent else ""
    return f"{record.kind}, {_VERIFICATION_WORDS.get(record.verification, record.verification)}, saved {record.created_at[:10]}{via}{where}"


def _whole(text: str) -> str:
    return " ".join(text.split())


def _short(text: str, limit: int = 220) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[: limit - 3].rstrip() + "..."


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
