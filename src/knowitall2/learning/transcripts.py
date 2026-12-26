"""Read Claude Code and Codex session logs into the events the learner may use.

Only the user's own messages, the assistant's visible text, and tool calls
with their results are kept. Thinking, harness attachments and meta records,
system reminders, task notifications, compaction summaries, side-chain
(helper agent) records, and KnowItAll2's own tool calls are dropped. Reports
that helper agents deliver through the user channel are labeled as agent
reports, never as user words, and so is what another chat or program sent in
the user's place (``typed_by_user``).
Codex helper-agent and non-interactive sessions, and headless Claude Code runs
(``claude -p`` and the Agent SDK, which other tools start), are not learned
from: like Codex ``exec`` runs, they hold an agent's brief, not the user's chat,
and learning them crowded the user's own chats out of the daily budget (on
2026-11-12, 281 of the 317 chats waiting for learning were headless runs).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

_SYSTEM_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_HARNESS_MARKERS = (
    "<task-notification>",
    "<command-name>",
    "<command-message>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "Caveat: The messages below were generated",
)
_AGENT_REPORT_MARKERS = ("[Subagent hand-back]", "<agent-message", "Another Claude session sent a message")
# A block the app wrapped in a tag of its own, such as <pasted_content id=...>...</pasted_content>.
_TAGGED = re.compile(r"<([a-z][a-z0-9_-]*)(?:\s[^<>]*)?>.*?</\1>", re.DOTALL)
_INTERRUPTED = re.compile(r"\[Request interrupted by user[^\]\n]*\]")
# A compacted chat goes on from a summary written as a user message. The summary can repeat anything the chat
# read, so it is never the user's own words; what it summarizes is earlier in the same log.
_COMPACTION_SUMMARY = "This session is being continued from a previous conversation"
_SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
_PATH_ONLY_TOOLS = frozenset({"Read", "Edit", "Write", "NotebookEdit", "MultiEdit"})
# Files whose contents are knowledge in words, not code or data.
DOCUMENT_SUFFIXES = (".md", ".markdown", ".txt", ".rst", ".adoc")
# The Read tool numbers each line ("12<tab>text"); the number is not part of the document.
_LINE_NUMBERS = re.compile(r"(?m)^[ \t]*\d+\t")


def is_document(path: str) -> bool:
    return path.casefold().endswith(DOCUMENT_SUFFIXES)
_SKIPPED_TOOLS = frozenset({"ToolSearch", "TodoWrite", "TaskStop", "SubagentHandback", "Skill", "EnterPlanMode", "ExitPlanMode"})
_WEB_TOOLS = frozenset({"WebSearch", "WebFetch"})
_OWN_TOOL_PREFIX = "mcp__knowitall2__"
# Claude Code records how each message came in; "sdk-cli", "sdk-ts" and "sdk-py" are runs another program
# started (``claude -p``, the Agent SDK), as opposed to the app, the terminal, or an editor.
_HEADLESS_ENTRYPOINT_PREFIX = "sdk-"


# The app's own notes in the user's place: a finished background task, "the app was quit, please continue".
_PROGRAM_NOTES = frozenset({"task_notification", "auto_continuation"})


def _mark(value: object) -> str | None:
    """A sender as Claude Code writes it, alone or as ``{"kind": ...}``; one of no known form is still a sender."""

    value = value.get("kind") if isinstance(value, dict) else value
    return value.replace("-", "_") if isinstance(value, str) else None if value is None else "unknown"


def _sender(record: dict[str, Any]) -> str | None:
    """Who sent the message: its own mark (``origin``) before its turn's (``turnOrigin``)."""

    given = record.get("attachment")
    marks = (given.get("origin") if isinstance(given, dict) else None, record.get("origin"), record.get("turnOrigin"))
    return next((mark for mark in map(_mark, marks) if mark is not None), None)


def typed_by_user(record: dict[str, Any]) -> bool:
    """Whether the user wrote what a Claude Code record holds in the user's place.

    Another chat's message or opening brief, a side chat's report, and what a program sent are logged there too, and
    Claude Code marks them (seen: ``host_synthetic``, ``peer``, ``sdk``, ``scheduled``). Everything that decides whose
    words these are asks here: learning, conversation history and pickup. What an older version left unmarked cannot
    be told apart and counts as the user's.
    """

    return not record.get("hostSaysNotTyped") and _sender(record) in (None, "human")


def is_program_note(record: dict[str, Any]) -> bool:
    """Whether the app itself wrote it. A scheduled task is marked as a notification too, but its turn says better."""

    return _sender(record) != "human" and (_mark(record.get("turnOrigin")) or _sender(record)) in _PROGRAM_NOTES


def _headless_claude(record: dict[str, Any]) -> bool:
    entrypoint = record.get("entrypoint")
    return isinstance(entrypoint, str) and entrypoint.startswith(_HEADLESS_ENTRYPOINT_PREFIX)


@dataclass(frozen=True)
class Event:
    kind: str  # "user", "assistant", "agent_report", or "tool"
    text: str
    tool: str | None = None
    output: str | None = None
    end: int = 0  # byte offset just past the log record that produced this event
    cwd: str | None = None  # the folder a command ran in, when the log records it apart from the command
    at: str | None = None  # when the log recorded it
    start: int = 0
    index: int = 0
    handed: bool = False  # an "agent_report" that stood in the user's place: another chat or program asked for this


@dataclass
class Session:
    agent: str
    session_id: str
    path: Path
    cwd: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    events: list[Event] = field(default_factory=list)
    left_out: list[str | None] = field(default_factory=list)   # when its agent asked, with KnowItAll2's own tool, that
    # the chat not be recorded or learned from


def claude_code_log_root() -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(configured).expanduser() if configured else Path.home() / ".claude"
    return base / "projects"


def claude_code_logs(root: Path | None = None) -> list[Path]:
    """Main session logs, newest first. Helper-agent logs live in subfolders and are skipped."""

    return [path for _, path in claude_code_listing(root)]


def claude_code_listing(root: Path | None = None) -> list[tuple[float, Path]]:
    """Each main session log with the time it was last written, newest first."""

    folder = root if root is not None else claude_code_log_root()
    found: list[tuple[float, Path]] = []
    for project in _scan(folder)[1]:
        found += _scan(project, _is_claude_code_log)[0]
    return _newest_first(found)


def codex_log_root() -> Path:
    configured = os.environ.get("CODEX_HOME")
    base = Path(configured).expanduser() if configured else Path.home() / ".codex"
    return base / "sessions"


def codex_logs(root: Path | None = None, *, stored: bool = False) -> list[Path]:
    """Codex session logs (``sessions/YYYY/MM/DD/rollout-*.jsonl``), newest first; see ``codex_listing``."""

    return [path for _, path in codex_listing(root, stored=stored)]


def codex_listing(root: Path | None = None, *, stored: bool = False) -> list[tuple[float, Path]]:
    """Each Codex session log with the time it was last written, newest first.

    Plain logs under ``sessions`` only, which is where a chat in use is. With ``stored``, also the ones Codex
    compressed in place or archived (``archived_sessions``), each named by its plain ``sessions`` spelling, the
    identity its learning progress has always had (``codex_store``); a transcript found in two forms at once
    (while Codex compresses it) is listed once.
    """

    from . import codex_store

    sessions = root if root is not None else codex_log_root()
    wanted = codex_store.is_rollout if stored else _is_rollout
    found: list[tuple[float, Path]] = []
    waiting = [sessions]
    while waiting:
        files, folders = _scan(waiting.pop(), wanted)
        found += files
        waiting += folders
    if not stored:
        return _newest_first(found)
    found += _scan(sessions.parent / codex_store.ARCHIVE, codex_store.is_rollout)[0]
    named: dict[str, tuple[float, Path]] = {}
    for modified, path in found:
        plain = codex_store.canonical(path)
        key = os.path.normcase(str(plain))
        if key not in named or path == plain:   # the plain file, when there is one, speaks for the transcript
            named[key] = (modified, plain)
    return _newest_first(list(named.values()))


def recent_codex_listing(root: Path | None = None, *, days: int = 2) -> list[tuple[float, Path]]:
    """The Codex logs in the date folders of the last ``days`` days, newest first.

    Codex files each session under the day it started, so this finds a
    current session without reading every log there ever was; a session that
    began earlier is only in ``codex_listing``.
    """

    folder = root if root is not None else codex_log_root()
    now = datetime.now(timezone.utc)
    days_wanted = {moment.strftime("%Y/%m/%d") for back in range(days)
                   for moment in (now - timedelta(days=back), (now - timedelta(days=back)).astimezone())}
    found: list[tuple[float, Path]] = []
    for day in sorted(days_wanted):
        found += _scan(folder.joinpath(*day.split("/")), _is_rollout)[0]
    return _newest_first(found)


def folder_listing(folder: Path) -> list[tuple[float, Path]]:
    """The session logs directly in ``folder`` with the time each was last written, newest first."""

    return _newest_first(_scan(folder, lambda name: name.endswith(".jsonl"))[0])


def session_logs() -> list[Path]:
    """Every agent's session logs, newest first, including Codex logs it compressed or archived."""

    return [path for _, path in _newest_first([*claude_code_listing(), *codex_listing(stored=True)])]


def is_codex_log(path: Path) -> bool:
    return path.name.startswith("rollout-")


ACTIVITY_TAIL_BYTES = 64 * 1024
ACTIVITY_MAX_BYTES = 1024 * 1024
# Codex writes timestamp first. A raw newline starts a JSONL record; quoted
# payload timestamps (including escaped newlines) cannot match this prefix.
_ACTIVITY_PREFIX = re.compile(rb'(?:\A|\n)[ \t]*\{[ \t]*"timestamp"[ \t]*:[ \t]*"([^"\r\n]{1,64})"')


def session_activity(path: Path, *, modified: float, now: datetime | None = None,
                     max_bytes: int = ACTIVITY_MAX_BYTES) -> float:
    """Recent Codex activity despite Windows delaying an open log's mtime.

    Read only timestamp prefixes, initially in a 64 KiB tail. If a large final
    record hides its prefix, extend backwards up to 1 MiB total. A complete
    prefix on a still-incomplete record counts as writing, never as learnable
    content. Unknown/malformed timestamps fall back to mtime so idle logs can
    still settle. Claude Code retains its existing mtime behavior.
    """

    if not is_codex_log(path):
        return modified
    from . import codex_store

    found = codex_store.physical(path)
    if found is None or found.name.endswith(codex_store.COMPRESSED):
        return modified  # Codex compresses only a chat that has gone quiet: its file's time is its activity
    latest_allowed = (now or datetime.now(timezone.utc)).timestamp() + 120
    limit = max(0, min(max_bytes, ACTIVITY_MAX_BYTES))
    try:
        with found.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            tail = b""
            while len(tail) < min(size, limit):
                length = min(ACTIVITY_TAIL_BYTES, size - len(tail), limit - len(tail))
                start = size - len(tail) - length
                stream.seek(start)
                chunk = stream.read(length)
                if len(chunk) != length:
                    break  # truncated/replaced while reading; try again next time
                tail = chunk + tail
                # The first byte might be mid-record; only trust it at BOF.
                bounded = tail
                if start:
                    bounded = tail[tail.find(b"\n") + 1:] if b"\n" in tail else b""
                stamps = []
                for match in _ACTIVITY_PREFIX.finditer(bounded):
                    try:
                        stamp = datetime.fromisoformat(match.group(1).decode("ascii").replace("Z", "+00:00"))
                        if stamp.tzinfo is not None and stamp.timestamp() <= latest_allowed:
                            stamps.append(stamp.timestamp())
                    except (ValueError, UnicodeError, OverflowError):
                        continue
                if stamps:
                    return max(modified, max(stamps))
    except OSError:
        pass
    return modified


def line_boundary(path: Path, *, window: int = 1 << 16) -> int:
    """The offset just past the last complete line, so a later read starts on a record."""

    from . import codex_store

    end = codex_store.status(path).st_size if is_codex_log(path) else path.stat().st_size
    with (codex_store.open_log(path) if is_codex_log(path) else path.open("rb")) as stream:
        while end > 0:
            start = max(0, end - window)
            stream.seek(start)
            index = stream.read(end - start).rfind(b"\n")
            if index >= 0:
                return start + index + 1
            end = start
    return 0


def read_session(path: Path, *, start: int = 0, stop: int | None = None) -> tuple[Session, int]:
    """Read a session log from byte offset ``start``, and no further than the line that reaches ``stop``."""

    reader = read_codex_session if is_codex_log(path) else read_claude_code_session
    return reader(path, start=start, stop=stop)


def _is_claude_code_log(name: str) -> bool:
    return name.endswith(".jsonl")


def _is_rollout(name: str) -> bool:
    return name.startswith("rollout-") and name.endswith(".jsonl")


def _scan(folder: Path, wanted: Callable[[str], bool] | None = None) -> tuple[list[tuple[float, Path]], list[Path]]:
    """The wanted files in ``folder`` with the time each was last written, and its subfolders.

    One directory listing gives both; on Windows it also carries each file's
    times, so this reads no file. A file deleted meanwhile is left out, and a
    missing or unreadable folder is empty.
    """

    files: list[tuple[float, Path]] = []
    folders: list[Path] = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):  # a linked folder could lead back here
                        folders.append(Path(entry.path))
                    elif wanted is not None and wanted(entry.name) and entry.is_file():
                        files.append((entry.stat().st_mtime, Path(entry.path)))
                except OSError:
                    continue  # deleted since the folder was listed
    except OSError:
        pass
    return files, folders


def _newest_first(found: list[tuple[float, Path]]) -> list[tuple[float, Path]]:
    return sorted(found, key=lambda item: item[0], reverse=True)


def read_claude_code_session(path: Path, *, start: int = 0, stop: int | None = None) -> tuple[Session, int]:
    """Parse ``path`` from byte offset ``start``; return the session and the offset read to.

    A trailing line without a newline may still be being written, so it is
    left for the next read.
    """

    session = Session(agent="claude-code", session_id=path.stem, path=path)
    pending: dict[str, tuple[str, dict[str, Any]]] = {}
    previous: dict[str, tuple[str, dict[str, Any]]] | None = None
    offset = start
    with path.open("rb") as stream:
        stream.seek(start)
        for raw in stream:
            if not raw.endswith(b"\n") or (stop is not None and offset >= stop):
                break
            offset += len(raw)
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if isinstance(record, dict):
                missing = [ident for ident in _claude_result_ids(record) if ident not in pending]
                if start and missing:
                    # The checkpoint can follow the assistant record that started
                    # a call. Recover outstanding calls, without replaying earlier
                    # events or persisting another copy of their (possibly secret)
                    # arguments. Only an orphaned result needs this one prefix read.
                    if previous is None:
                        history, previous = _claude_prefix(path, start)
                        session.cwd = session.cwd or history.cwd
                        session.session_id = history.session_id
                    for ident in missing:
                        call = previous.pop(ident, None)
                        if call is not None:
                            pending[ident] = call
                before = len(session.events)
                _consume(record, session, pending)
                at = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None
                for index in range(before, len(session.events)):
                    session.events[index] = replace(session.events[index], end=offset, at=at,
                                                    start=offset - len(raw), index=index - before)
    return session, offset


def _claude_result_ids(record: dict[str, Any]) -> list[str]:
    if (record.get("type") != "user" or any(record.get(flag) for flag in
            ("isSidechain", "isMeta", "isApiErrorMessage", "isCompactSummary", "isVisibleInTranscriptOnly"))):
        return []
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [block["tool_use_id"] for block in content if isinstance(block, dict)
            and block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str)
            ] if isinstance(content, list) else []


def _claude_prefix(path: Path, end: int) -> tuple[Session, dict[str, tuple[str, dict[str, Any]]]]:
    """Parser dependencies at a checkpoint; old results remove completed calls.

    This is lazy and read at most once per resumed read. Ordinary incremental
    reads still seek directly to their offset. No prior event is emitted again.
    """

    history = Session(agent="claude-code", session_id=path.stem, path=path)
    pending: dict[str, tuple[str, dict[str, Any]]] = {}
    with path.open("rb") as stream:
        while stream.tell() < end:
            raw = stream.readline()
            if not raw.endswith(b"\n"):
                break
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if isinstance(record, dict):
                _consume(record, history, pending)
                history.events.clear()
    return history, pending


def _consume(record: dict[str, Any], session: Session, pending: dict[str, tuple[str, dict[str, Any]]]) -> None:
    kind = record.get("type")
    queued = queued_words(record) if kind == "attachment" else []
    if kind not in {"user", "assistant"} and not queued or record.get("isSidechain") or record.get("isMeta"):
        return
    if _headless_claude(record):
        return
    if record.get("isApiErrorMessage") or record.get("isCompactSummary") or record.get("isVisibleInTranscriptOnly"):
        return
    if session.cwd is None and isinstance(record.get("cwd"), str):
        session.cwd = record["cwd"]
    if isinstance(record.get("sessionId"), str):
        session.session_id = record["sessionId"]
    timestamp = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None
    if timestamp:
        session.started_at = session.started_at or timestamp
        session.ended_at = timestamp
    if queued:
        # Some logs may hold one as a message too. It then counts twice, which does no harm; guessing which later
        # message is the repeat would lose a real one, such as a second "yes".
        for text in queued:
            _add_user_text(session, text)
        return
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    content = message.get("content")
    if kind == "assistant":
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = _clean(block.get("text"))
                if text:
                    session.events.append(Event("assistant", text))
            elif block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                name = str(block.get("name") or "tool")
                arguments = block.get("input") if isinstance(block.get("input"), dict) else {}
                if name == "mcp__knowitall2__conversations" and arguments.get("action") == "exclude":
                    session.left_out.append(timestamp)
                pending[block["id"]] = (name, arguments)
        return
    typed, note = typed_by_user(record), is_program_note(record)   # of the text; a tool's result stands either way
    if isinstance(content, str):
        if not note:
            _add_user_text(session, content, typed=typed)
        return
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            if not note:
                _add_user_text(session, block.get("text"), typed=typed)
        elif block.get("type") == "tool_result":
            call = pending.pop(str(block.get("tool_use_id")), None)
            if call is not None:
                event = _tool_event(call[0], call[1], _result_text(block.get("content")))
                if event is not None:
                    session.events.append(event)


def queued_words(record: dict[str, Any]) -> list[str]:
    """What the user typed while the agent was working, which Claude Code logs as an attachment and not as a message.
    Another chat's message and a finished background task arrive the same way; they are not the user's."""

    given = record.get("attachment")
    if not isinstance(given, dict) or given.get("type") != "queued_command" or given.get("commandMode") != "prompt":
        return []
    if given.get("isMeta") or not typed_by_user(record):
        return []
    prompt = given.get("prompt")
    texts = [prompt] if isinstance(prompt, str) else [
        block.get("text") for block in (prompt if isinstance(prompt, list) else [])
        if isinstance(block, dict) and block.get("type") == "text"]
    return [text for text in texts if isinstance(text, str) and text.strip()]


def _add_user_text(session: Session, value: object, *, typed: bool = True) -> None:
    text = _clean(value)
    if not text or any(marker in text for marker in _HARNESS_MARKERS) or text.startswith(_COMPACTION_SUMMARY):
        return
    if any(marker in text for marker in _AGENT_REPORT_MARKERS):
        session.events.append(Event("agent_report", text))
        return
    # What the app wraps in tags (pasted text, which may hold words the user did not write; a page or file the
    # user had open; a shell command's output) and its interrupt notices are not the user's words; what the
    # user typed around them is.
    text = _INTERRUPTED.sub("", _TAGGED.sub("", text)).strip()
    if text:
        session.events.append(Event("user", text) if typed else Event("agent_report", text, handed=True))


# A live read of a linked system (``knowitall2 source read``, in any wrapper) is never learned from: what it
# shows is the system's data now, not knowledge (docs/live-reads-plan.md). Its output also carries a marker.
_LIVE_READ = re.compile(r"""knowitall2\b.*?\bsource\b[\\"']*\s+[\\"']*read\b""", re.IGNORECASE | re.DOTALL)
_LIVE_READ_MARKER = "[knowitall2 live read: not kept]"


def live_read(command: str, output: str = "") -> bool:
    return bool(_LIVE_READ.search(command or "")) or _LIVE_READ_MARKER in (output or "")


# What a command showed of past conversations (``knowitall2 conversations``, a chat's log) was learned from when it was said, if at
# all: read again it is neither new nor said in this chat.
PAST_CONVERSATIONS = "[knowitall2 past conversations: not kept]"
_PAST_READ = re.compile(
    r"""knowitall2(?:\.exe)?[\\"',\s]+(?:conversations[\\"',\s]+(?:search|show|sources|list|delete)|pickup(?!\.))\b"""
    # A chat's own log, which an agent reads to take over that chat's work (``pickup``): it is named after the chat.
    r"""|(?:rollout-[\dT-]+-)?[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}\.jsonl\b""", re.I)


def past_conversations(command: str, output: str = "") -> bool:
    return PAST_CONVERSATIONS in (output or "") or bool(_PAST_READ.search(command or ""))


def _tool_event(name: str, arguments: dict[str, Any], output: str) -> Event | None:
    if name.startswith(_OWN_TOOL_PREFIX) or name in _SKIPPED_TOOLS:
        return None
    # An edit or a helper agent's task may name a chat's log or that command without showing what is in it.
    reads = name not in {"Edit", "MultiEdit", "Write", "NotebookEdit", "Agent"}
    if past_conversations(json.dumps(arguments, ensure_ascii=False) if reads else "", output):
        return None
    if live_read(json.dumps(arguments, ensure_ascii=False), output):
        return None
    if name in _SHELL_TOOLS:
        return Event("tool", str(arguments.get("command") or ""), tool=name, output=output)
    if name in _PATH_ONLY_TOOLS:
        path = arguments.get("file_path") or arguments.get("notebook_path") or ""
        if name == "Read" and is_document(str(path)):
            # A document the agent read (a handoff, state file, or notes) is knowledge; code stays path only.
            return Event("tool", str(path), tool=name, output=_LINE_NUMBERS.sub("", output))
        return Event("tool", str(path), tool=name)
    if name in _WEB_TOOLS:
        return Event("tool", str(arguments.get("query") or arguments.get("url") or ""), tool=name)
    if name in {"Grep", "Glob"}:
        target = " in ".join(str(part) for part in (arguments.get("pattern"), arguments.get("path")) if part)
        return Event("tool", target, tool=name, output=output)
    if name == "Agent":
        return Event("tool", str(arguments.get("description") or ""), tool=name, output=output)
    compact = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    return Event("tool", compact, tool=name, output=output)


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return _clean(content)
    if isinstance(content, list):
        parts = [str(item.get("text")) for item in content if isinstance(item, dict) and item.get("type") == "text"]
        return _clean("\n".join(parts))
    return ""


def _clean(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return _SYSTEM_REMINDER.sub("", value).strip()


# Codex ------------------------------------------------------------------------

# MCP servers whose calls are memory lookups, not work: KnowItAll2 itself.
_CODEX_OWN_SERVERS = frozenset({"knowitall2"})
# A message another Codex session delegated arrives as a user message; it is not the user's words.
_CODEX_DELEGATION = "<codex_delegation>"
_CODEX_SESSION_ID = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")
_CODEX_SHELL_FLAGS = frozenset({"-Command", "-command", "-c", "-lc", "/C", "/c"})
_CODEX_META_LINES = 20


def read_codex_session(path: Path, *, start: int = 0, stop: int | None = None) -> tuple[Session, int]:
    """Parse a Codex rollout from byte offset ``start``; return the session and the offset read to.

    Codex records each finished step as an ``item_completed`` event, which is
    all the learner needs. Helper-agent (subagent) and non-interactive
    (``exec``) sessions yield no events. ``path`` is the plain spelling; a log
    Codex compressed or archived is read where it is now (``codex_store``), and
    one that cannot be read raises ``codex_store.UnreadableLog``.
    """

    from . import codex_store

    path = codex_store.canonical(path)
    match = _CODEX_SESSION_ID.search(path.name)
    session = Session(agent="codex", session_id=match.group(1) if match else path.stem, path=path)
    meta = _codex_meta(path)
    if isinstance(meta.get("id"), str):
        session.session_id = meta["id"]
    if isinstance(meta.get("cwd"), str):
        session.cwd = meta["cwd"]
    learnable = _interactive_codex(meta)
    offset = start
    with codex_store.open_log(path) as stream:
        stream.seek(start)
        for raw in stream:
            if not raw.endswith(b"\n") or (stop is not None and offset >= stop):
                break
            offset += len(raw)
            if not learnable or (b'"item_completed"' not in raw and b'"turn_context"' not in raw):
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if isinstance(record, dict):
                before = len(session.events)
                _consume_codex(record, session)
                at = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None
                for index in range(before, len(session.events)):
                    session.events[index] = replace(session.events[index], end=offset, at=at,
                                                    start=offset - len(raw), index=index - before)
    return session, offset


def _interactive_codex(meta: dict[str, Any]) -> bool:
    source = meta.get("source")
    return not (isinstance(source, dict) or source == "exec")


def session_folder(path: Path, *, interactive_only: bool = False) -> str | None:
    """The folder a session worked in, read cheaply from the start of its log."""

    if is_codex_log(path):
        meta = _codex_meta(path)
        if interactive_only and not _interactive_codex(meta):
            return None
        cwd = meta.get("cwd")
        return cwd if isinstance(cwd, str) and cwd else None
    try:
        with path.open("rb") as stream:
            for _, raw in zip(range(50), stream):
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(record, dict) and isinstance(record.get("cwd"), str) and record["cwd"]:
                    if interactive_only and _headless_claude(record):
                        return None
                    return record["cwd"]
    except OSError:
        pass
    return None


def _codex_meta(path: Path) -> dict[str, Any]:
    """The session's ``session_meta`` payload, which Codex writes first; empty when it cannot be read."""

    from . import codex_store

    try:
        with codex_store.open_log(path) as stream:
            for _, raw in zip(range(_CODEX_META_LINES), stream):
                if b'"session_meta"' not in raw:
                    continue
                record = json.loads(raw)
                payload = record.get("payload") if isinstance(record, dict) else None
                return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        pass
    return {}


def _consume_codex(record: dict[str, Any], session: Session) -> None:
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    if record.get("type") == "turn_context":
        if session.cwd is None and isinstance(payload.get("cwd"), str):
            session.cwd = payload["cwd"]
        return
    if record.get("type") != "event_msg" or payload.get("type") != "item_completed":
        return
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    if (item.get("type") == "McpToolCall" and item.get("server") in _CODEX_OWN_SERVERS and item.get("tool") == "conversations"
            and isinstance(item.get("arguments"), dict) and item["arguments"].get("action") == "exclude"):
        session.left_out.append(record.get("timestamp") if isinstance(record.get("timestamp"), str) else None)
    timestamp = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None
    if timestamp:
        session.started_at = session.started_at or timestamp
        session.ended_at = timestamp
    event = _codex_event(item)
    if event is not None:
        session.events.append(event)


def _codex_event(item: dict[str, Any]) -> Event | None:
    kind = item.get("type")
    if kind == "UserMessage":
        text = _codex_text(item.get("content"))
        if not text:
            return None
        if text.startswith(_CODEX_DELEGATION):
            return Event("agent_report", text)
        if text.startswith(("<", _COMPACTION_SUMMARY)) or any(marker in text for marker in _HARNESS_MARKERS):
            return None  # injected context, such as <environment_context>
        return Event("user", text)
    if kind == "AgentMessage":
        text = _codex_text(item.get("content"))
        return Event("assistant", text) if text else None
    if kind == "CommandExecution":
        output = item.get("aggregated_output")
        if not isinstance(output, str):
            output = "\n".join(part for part in (item.get("stdout"), item.get("stderr")) if isinstance(part, str))
        exit_code = item.get("exit_code")
        if isinstance(exit_code, int) and exit_code != 0:
            output = f"(exit code {exit_code})\n{output}"
        folder = item.get("cwd") if isinstance(item.get("cwd"), str) else None
        command = _codex_command(item.get("command"))
        if live_read(command, str(output or "")) or past_conversations(command, str(output or "")):
            return None
        return Event("tool", command, tool="shell", output=_clean(output), cwd=folder)
    if kind == "McpToolCall":
        server = str(item.get("server") or "")
        if server in _CODEX_OWN_SERVERS:
            return None
        arguments = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
        result = item.get("result") if isinstance(item.get("result"), dict) else {}
        return Event(
            "tool", json.dumps(arguments, ensure_ascii=False, sort_keys=True), tool=f"{server}.{item.get('tool')}",
            output=_result_text(result.get("content")),
        )
    if kind == "FileChange":
        changes = item.get("changes") if isinstance(item.get("changes"), dict) else {}
        described = [
            f"{change.get('type', 'change')} {name}" if isinstance(change, dict) else str(name)
            for name, change in changes.items()
        ]
        return Event("tool", "; ".join(described), tool="FileChange") if described else None
    if kind == "WebSearch":
        query = item.get("query")
        return Event("tool", query, tool="WebSearch") if isinstance(query, str) and query else None
    if kind == "FunctionCallOutput":
        # A chat that another agent or ChatGPT (through Work Partners) opened with codex_app.create_thread gets its
        # task as that call's output, not as a user message.
        text = _codex_text(item.get("output"))
        return Event("agent_report", text) if text.startswith(_CODEX_DELEGATION) else None
    return None


def is_delegated_task(event: Event) -> bool:
    """Whether ``event`` is the task another agent handed this chat: work asked for, though not in the user's words."""

    return event.kind == "agent_report" and (event.handed or event.text.startswith(_CODEX_DELEGATION))


def _codex_text(content: object) -> str:
    if isinstance(content, str):
        return _clean(content)
    if not isinstance(content, list):
        return ""
    parts = [str(part.get("text")) for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)]
    return _clean("\n".join(parts))


def _codex_command(command: object) -> str:
    """The script a shell was asked to run, or the command line itself."""

    if isinstance(command, list):
        words = [str(word) for word in command]
        if len(words) >= 3 and words[-2] in _CODEX_SHELL_FLAGS:
            return words[-1]
        return " ".join(words)
    return str(command or "")
