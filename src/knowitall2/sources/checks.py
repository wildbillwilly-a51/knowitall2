"""Agents check what the resolver could not decide (docs/source-identity-design.md, "Nobody has to sort records by
hand").

Each pair of a suggestion or conflict becomes an optional, look-only request (an agent task of kind
``same_machine``): "are these two records one machine?", with what is known about each. Agents see one in a
briefing when nothing closer to their work is waiting, and answer with ``settle`` (same_machine or
different_machines, what they saw). A certain answer becomes an assertion, which every computer's resolver
reads. A few are being shown at a time; one is asked again only when its evidence changes; one nobody answered in a month
is given up. Unanswered checks harm nothing: the records stay separate rows. The owner is never asked.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..store import Store

KIND = "same_machine"
MAX_OPEN = 3
GIVE_UP_DAYS = 30
CHOICES = ("same_machine", "different_machines")


def _facet(check: dict[str, Any]) -> str:
    first, second = check["pair"]
    return f"{check['fingerprint']}|{first}|{second}"


def _pair(task: dict[str, Any]) -> tuple[str, str] | None:
    parts = str(task.get("facet") or "").split("|")
    return (parts[1], parts[2]) if len(parts) == 3 else None


def _parse(value: str) -> datetime:
    return datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")


def keep_up(memory: Any, *, now: str | None = None) -> dict[str, int]:
    """Open checks for what the resolver left, close the ones no longer needed, give up month-old ones. Runs in
    upkeep, beside the other agent requests; it makes no model call."""

    from ..review import BROAD_OFFERS, ask_identity
    from . import resolve

    store: Store = memory.store
    moment = now or memory.now()
    counts = {"machine checks asked": 0, "machine checks no longer needed": 0, "machine checks given up": 0}
    try:
        resolution = resolve.view(store)
    except Exception:   # a resolver problem never stops upkeep
        return counts
    wanted = {_facet(check): check for check in resolution.checks}
    asked = {task["facet"] for task in store.tasks(status=None, kind=KIND)}
    still_open = 0
    for task in store.tasks(status="open", kind=KIND):
        if task["facet"] not in wanted:
            store.update_task(task["id"], status="done", result="no longer needed", now=moment)
            counts["machine checks no longer needed"] += 1
        elif _parse(moment) - _parse(task["created_at"]) > timedelta(days=GIVE_UP_DAYS):
            store.update_task(task["id"], status="given_up", now=moment)
            counts["machine checks given up"] += 1
        elif task["offered"] < BROAD_OFFERS:
            still_open += 1   # one no briefing shows any more keeps no other from being asked
    # Records still shown twice first, then rows matched by name to verify.
    for facet, check in sorted(wanted.items(), key=lambda item: (item[1]["verify"], item[0])):
        if still_open >= MAX_OPEN:
            break
        if facet in asked:
            continue   # asked before with the same evidence: asked again only when it changes
        ask_identity(memory, check, facet)
        still_open += 1
        counts["machine checks asked"] += 1
    return counts


def settle(memory: Any, task: dict[str, Any], *, choice: str, found: str, certain: bool) -> str:
    """An agent's answer to a machine check."""

    from . import assertions

    if choice not in CHOICES:
        return ("For this request, choice is same_machine (the two records are one machine) or different_machines; "
                "nothing was recorded.")
    from . import resolve

    pair = _pair(task)
    now = memory.now()
    kind = "same_as" if choice == "same_machine" else "not_same_as"
    with memory.store.transaction():
        # Checked again inside the write, from the records as they are now (not a cached view): when what the agent
        # was shown changed since it was asked (a poll, another answer), the answer is not applied to records it may
        # no longer describe, and a fresh check is asked with what is known now.
        current = {_facet(check) for check in resolve.work(memory.store).checks}
        if pair is None or task["facet"] not in current:
            memory.store.update_task(task["id"], status="done", result="no longer applies", now=now)
            return ("What KnowItAll2 knows about those records changed since this was asked, so nothing was "
                    "recorded. Thanks.")
        if not (certain and found):
            memory.store.update_task(task["id"], now=now,
                                     result=f"{memory.agent or 'an agent'} could not tell: {found}"[:600])
            return "Thanks. Your note is kept; the records stay as they are and the check stays open."
        try:
            row = assertions.say(memory.store, kind, pair[0], pair[1], by=memory.agent or "an agent",
                                 reason=found, evidence=[found], now=now)
        except assertions.AssertionError_:
            memory.store.update_task(task["id"], status="done", result="no longer needed", now=now)
            return "Those records changed since, so nothing was needed. Thanks."
    memory.store.update_task(task["id"], status="done", result=row["id"], now=now)
    said = "one machine" if kind == "same_as" else "two machines"
    return f"Recorded: {said} ({row['id']}). Every computer's Inventory shows it from its next sync. Thanks."
