"""Turning conversation history on and off, its limits, and what it says about itself: for the app and the CLI."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from . import conversation_delete, conversation_settings, journal
from .conversation_store import Archive, archive_path, exists

# What the user agrees to, in the same words wherever they are asked.
CONSENT = (
    "What is kept: what you and your agents say to each other in Claude Code and Codex on this computer, short notes of "
    "commands that failed, and which passage each memory came from. Files, large pasted blocks, agents' private "
    "reasoning and what other commands printed are left out. Known kinds of passwords and keys are removed first, but a "
    "filter can miss one.",
    "Where: one file in your own user folder on this computer. It is not encrypted, the same as the chat logs Claude Code "
    "and Codex already keep there. It is not sent to your KnowItAll2 server or your other computers, and it is not in "
    "KnowItAll2's backups, so if this computer is lost, it is lost.",
    "How long: {days} days after a chat goes quiet, or until the file reaches {size}, when the oldest chats go first. You "
    "can delete any chat sooner.",
    "Who can read it: your agents can search it. What a search finds becomes part of that agent's chat, so it goes to the "
    "company behind that agent (Anthropic or OpenAI), the same as anything else in the chat. An agent sees the current "
    "project's chats unless it asks to search all of them.",
    "To keep a chat out, say \"don't record this chat\" in it at any time.",
)
CONSENT_OLD = ("Older chats are a separate choice: it also reads the Claude Code and Codex logs still on this computer from "
               "before you turned this on, back to the same time limit.")


def consent(settings: conversation_settings.ConversationSettings | None = None) -> list[str]:
    chosen = settings or conversation_settings.load()
    return [part.format(days=chosen.keep_days, size=size_words(chosen.max_megabytes * 1024 * 1024))
            if "{" in part else part for part in CONSENT]


def size_words(size: int) -> str:
    megabytes = size / (1024 * 1024)
    if megabytes >= 1000:
        return f"{megabytes / 1024:.1f}".rstrip("0").rstrip(".") + " GB"
    return f"{max(1, round(megabytes))} MB" if size else "0 MB"


def status() -> dict[str, Any]:
    """Counts and settings only, never a word of any chat: this is all a server's view of the computer may read."""

    settings = conversation_settings.load()
    found: dict[str, Any] = {
        "on": settings.on, "old_chats": settings.old_chats, "keep_days": settings.keep_days,
        "max_megabytes": settings.max_megabytes, "since": settings.periods[-1][0] if settings.on else None,
        "consent": consent(settings), "consent_old": CONSENT_OLD, "kept": None, "problem": None,
    }
    if exists():
        try:
            with Archive() as archive:
                found["kept"] = {**archive.summary(), "pending_deletions": conversation_delete.pending(archive)}
        except Exception as exc:
            found["problem"] = f"The history file could not be read ({type(exc).__name__})."
            journal.problem("conversation history", f"its status could not be read: {type(exc).__name__}: {exc}")
    return found


def change(*, on: bool | None = None, old_chats: bool | None = None, keep_days: int | None = None,
           max_megabytes: int | None = None, agent: str = "cli") -> list[str]:
    """Apply the user's choices; what changed, in words."""

    before = conversation_settings.load(to_change=True)
    settings = conversation_settings.limited(before, keep_days=keep_days, max_megabytes=max_megabytes)
    if on is not None:
        settings = conversation_settings.turned_on(settings) if on else conversation_settings.turned_off(settings)
    if old_chats is not None:
        if old_chats and not settings.on:
            raise ValueError("Turn conversation history on first; adding older chats is a second choice.")
        settings = replace(settings, old_chats=old_chats)
    if settings == before:
        if on:
            _start_background()   # asked for again: repairs a missing wakeup task
        return []
    conversation_settings.save(settings)
    said = []
    if settings.on != before.on:
        said.append("Conversation history is on." if settings.on else
                    "Conversation history is off. What it already holds stays until you delete it or it gets too old, and "
                    "agents cannot search it.")
    if settings.old_chats != before.old_chats:
        said.append("Older chats are being added in the background." if settings.old_chats else
                    "No more older chats are added; those already added stay.")
    if (settings.keep_days, settings.max_megabytes) != (before.keep_days, before.max_megabytes):
        said.append(f"Chats are kept for {settings.keep_days} days after they go quiet, up to "
                    f"{size_words(settings.max_megabytes * 1024 * 1024)}.")
    for line in said:
        journal.record_standalone("settings", line, outcome="on" if settings.on else "off", agent=agent)
    _start_background()
    return said


def _start_background() -> None:
    """The Windows wakeup follows the choice, and a first pass starts now instead of at the next chat."""

    from .hooks import maybe_start_learner
    from .learning.wakeup import reconcile

    try:
        reconcile()
        maybe_start_learner(force=True)
    except Exception as exc:
        journal.problem("conversation history", f"background work could not be started: {type(exc).__name__}: {exc}")


def location() -> str:
    return str(archive_path())
