"""Read one Claude Code or Codex log into the passages conversation history may keep.

One pass over the log, always from its start: whether a passage may be kept can depend on what came before it (a
live read of a linked system, a request not to record the chat). What was already stored is skipped by the store
(``conversation_store``), so a repeat read writes nothing.

Kept: the user's own words and the agent's visible replies, a confirmed save's memory id, and a short
excerpt of a command that failed. Never kept: private reasoning, injected instructions, helper agents' text, pasted
text, attachments, and other command output.

A live read of a linked system is never kept (docs/live-reads-plan.md). The agent's replies in the rest of that turn
are withheld, and so is any later passage that repeats what the live read showed.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .learning import codex_store, transcripts
from .secrets import redact

LIVE = "[live lookup context withheld]"
FAILURE_CHARACTERS = 300
FAILURES_KEPT = 200
INPUT_CHARACTERS = 500
_SHINGLE = 4
_LIVE_TEXT_LIMIT = 200_000
_CODEX_CALLS = frozenset({"custom_tool_call", "custom_tool_call_output", "function_call", "function_call_output"})
_EXIT_CODE = re.compile(r"^\s*Exit code [1-9]\d*\b")
_SAVED = re.compile(r"^(Saved|Already known as) \[(k-[0-9a-f]{10})\]")

# --- A request not to record the chat ---------------------------------------------------------------------------
#
# The sentence, or a part of it between commas or an "and", must itself be the request, from its first word to where
# it ends: "don't save this chat", not "don't save the chat until the user clicks Send", which is about a program.
# "Session", "thread" and "discussion" are also words of programming, so they count only with "record", "remember" and
# "learn from"; and "forget this chat" mostly means "let us go on", so it is not one. Any other wording is the agent's
# to understand: its ``conversations`` tool has an action for it.

_OURS = r"(?:this|our)\s+(?:(?:whole|entire|current|coding|claude|claude\s+code|codex)\s+)?"
_CHAT = rf"(?:{_OURS}(?:chat|conversation)(?:\s+session)?(?:['’]s\s+contents?)?)"
_ALSO = rf"(?:{_OURS}(?:chat|conversation|session|thread|discussion)(?:['’]s\s+contents?)?)"
_VERB = r"(?:record|archive|save|remember|store|log|learn\s+(?:anything\s+)?from|(?:keep|make)\s+(?:a|any)\s+(?:record|copy|history)\s+of)"
_DOING = r"(?:recording|archiving|saving|remembering|storing|logging|learning\s+from)"
_DONE = r"(?:recorded|archived|saved|remembered|stored|logged|learned\s+from)"
_OR = r"(?:\s*,\s*(?:or\s+|and\s+)?|\s*/\s*|\s+or\s+|\s+and\s+)"
_VERBS, _DOINGS, _DONES = (rf"{one}(?:{_OR}{one}){{0,4}}" for one in (_VERB, _DOING, _DONE))
_SURE = r"(?:record|remember|learn\s+(?:anything\s+)?from|(?:keep|make)\s+(?:a|any)\s+(?:record|history)\s+of)"
_PART_OF = r"(?:(?:any(?:thing)?|any\s+part|what\s+(?:we|i|you)\s+say|what\s+is\s+said)\s+(?:of|from|in|about)\s+)"
_WHAT = rf"(?:{_PART_OF}?{_CHAT})"
_NOT = r"(?:(?:please\s+)?(?:do\s+not|don['’]?t|let['’]?s\s+not|let\s+us\s+not|never|no\s+longer)(?:\s+ever)?)"
_DO = rf"(?:{_VERBS}\s+{_WHAT}|{_SURE}(?:{_OR}{_SURE}){{0,3}}\s+{_PART_OF}?{_ALSO}|save\s+{_PART_OF}{_ALSO})"
_PLACE = (r"(?:conversation\s+|chat\s+)?(?:history|memory|memories|notes|records?|project|knowitall2?)")
_REQUEST = re.compile(
    r"(?:" + "|".join((
        rf"{_NOT}\s+{_DO}",
        rf"stop\s+{_DOINGS}\s+{_WHAT}",
        rf"no\s+{_DOINGS}\s+(?:of\s+)?{_WHAT}",
        rf"(?:could|can|would|will)\s+(?:you|we)\s+(?:please\s+)?not\s+{_DO}",
        rf"i\s+(?:do\s+not|don['’]?t)\s+want\s+you\s+to\s+{_DO}",
        rf"i\s+(?:do\s+not|don['’]?t)\s+want\s+{_WHAT}\s+(?:to\s+be\s+|being\s+)?{_DONES}",
        rf"i(?:['’]d|\s+would)?\s+(?:like|want|prefer|need)\s+you\s+(?:not\s+to|to\s+not)\s+{_DO}",
        rf"i(?:['’]d|\s+would)?\s+(?:like|want|prefer|need)\s+{_WHAT}\s+(?:not\s+(?:to\s+be\s+)?|to\s+not\s+be\s+){_DONES}",
        rf"{_CHAT}\s+(?:does\s+not|doesn['’]?t|must\s+not|mustn['’]?t|should\s+not|shouldn['’]?t|is\s+not\s+to|"
        rf"isn['’]?t\s+to|may\s+not)\s+(?:get|be)\s+{_DONES}",
        rf"(?:make|be)\s+sure\s+(?:that\s+)?{_CHAT}\s+(?:is\s+not|isn['’]?t|does\s+not\s+get|doesn['’]?t\s+get)\s+{_DONES}",
        rf"{_ALSO}\s+(?:is|stays|should\s+(?:be|stay)|must\s+(?:be|stay)|needs\s+to\s+(?:be|stay))\s+off[\s-]+the[\s-]+record",
        rf"keep\s+{_ALSO}\s+off[\s-]+the[\s-]+record",
        rf"(?:keep|leave)\s+{_CHAT}\s+out\s+of\s+(?:the\s+|your\s+|my\s+)?{_PLACE}",
        rf"{_NOT}\s+(?:add|put)\s+{_CHAT}\s+(?:in|to|into)\s+(?:the\s+|your\s+|my\s+)?{_PLACE}",
        rf"{_CHAT}\s+is\s+(?:private|confidential|sensitive)\s*(?:,|;|-|–|—)?\s*(?:so\s+|and\s+)?{_NOT}\s+{_VERBS}\s+it",
        r"(?:this\s+is\s+)?off\s+the\s+record(?=\s*(?:[:,]|$))",
    )) + r")"
    # Where the request may go on without being about something else.
    r"(?=\s*(?:$|[,;:()\-–—])|\s+(?:please|thanks|thank\s+you|at\s+all|any\s?where|ever|again|today|for\s+(?:me|now)|because|"
    r"since|whether|until\s+i|and|or|but)\b"
    rf"|\s+(?:in|into|to|int|with|using)\s+(?:the\s+|t?he\s+|this\s+|your\s+|my\s+)?{_PLACE}\b)", re.I)
_LEAD = re.compile(
    r"(?:(?:please|pls|ok(?:ay)?|hey|hi|oh|well|so|and|but|also|then|now|just|claude|codex|note|reminder|again|btw|fyi|"
    r"actually|sorry|important|first|one\s+(?:more\s+)?thing|ps|from\s+(?:now|here)\s+on|"
    r"by\s+the\s+way|i\s+said|as\s+i\s+said|like\s+i\s+said|if\s+(?:possible|you\s+can|you\s+could)|for\s+now)\b[\s,:]*)+", re.I)
_PART = re.compile(r"[,;]\s*|\s+[-–—]+\s+|\s+(?=(?:and|but|so)\s)", re.I)
_QUOTED = re.compile(r"^[ \t]*(?:>|[+-]?[ \t]*(?:#|//)).*|`[^`]*`|(?<!\w)\"[^\"]*\"(?!\w)|“[^”]*”|(?<!\w)'[^']*'(?!\w)")   # in one line
_EMPHASIS = re.compile(r"\*+|(?<!\w)_{1,3}|_{1,3}(?!\w)")
# The rest of a sentence that only supposes the request, or talks about its words.
_SUPPOSED = re.compile(r"\b(?:if|when|whenever|unless|until|suppose|imagine|says?|such\s+as|e\.g|example|phrases?|why|"
                       r"whether|how|asks?|types?|user|users)\b", re.I)
_FINE = re.compile(r"\b(?:if\s+(?:possible|you\s+can|you\s+could)|(?:as\s+|like\s+)?i\s+said)\b", re.I)
_REQUEST_WORDS = re.compile(r"record|archiv|sav|remember|stor|log|learn|keep|leave|add|put", re.I)
_LINE = 5000   # longer ones are pasted data; only their ends are looked at


def asks_not_to_record(text: str) -> bool:
    """Whether the user asks, for this chat itself, that it not be recorded; not a quoted or supposed request, nor
    one about a program that records chats."""

    if not _REQUEST_WORDS.search(text):
        return False
    parts = text.split("```")
    if len(parts) % 2:   # every second one is a block of code; with one mark too many, which ones cannot be told
        parts = parts[::2]
    text = " … ".join(parts)
    return any(_line_asks(line) for line in text.split("\n") if _REQUEST_WORDS.search(line))


def _line_asks(line: str) -> bool:
    if len(line) > 2 * _LINE:
        return _line_asks(line[:_LINE]) or _line_asks(line[-_LINE:])
    plain = _EMPHASIS.sub("", _QUOTED.sub(" … ", line))
    for sentence in re.split(r"[.!?]+", plain):
        if len(sentence) > 2000 or not _REQUEST_WORDS.search(sentence):
            continue
        starts = [0, *(found.end() for found in _PART.finditer(sentence))]
        reached = -1
        for start in starts:
            if start <= reached:
                continue   # only blanks and dashes since the last one, which was looked at from here
            reached = _blank(sentence, start)
            if lead := _LEAD.match(sentence, reached):
                start = lead.end()
            if _REQUEST.match(sentence, _blank(sentence, start)) and not _SUPPOSED.search(
                    _FINE.sub("", sentence[:start])):
                return True
    return False


def _blank(text: str, at: int) -> int:
    while at < len(text) and (text[at].isspace() or text[at] in "-–—(["):
        at += 1
    return at


# A chat another agent session started opens with that agent's brief, in the user's place in the log.
NOT_TYPED = "[sent by another agent session, not typed by the user]\n"


def _sent_by_an_agent(record: dict[str, Any]) -> bool:
    return record.get("hostSaysNotTyped") is True or record.get("turnOrigin") in {"host_synthetic", "peer"}


def _excludes(arguments: object) -> bool:
    """The agent's own call that leaves this chat out: found in the chat's log, so no chat has to be guessed."""

    return isinstance(arguments, dict) and arguments.get("action") == "exclude"


# --- What a live read showed -----------------------------------------------------------------------------------

class _LiveReads:
    """Withholds what a chat repeats of live reads; what they showed is held only while the log is read."""

    def __init__(self) -> None:
        self.seen = False
        self.turn = False
        self._runs: set[tuple[str, ...]] = set()
        self._names: set[str] = set()

    def called(self) -> None:
        self.seen = self.turn = True

    def showed(self, output: str) -> None:
        self.called()
        text = output[:_LIVE_TEXT_LIMIT]
        words = _words(text)
        if len(words) < _SHINGLE:
            if words:
                self._runs.add(tuple(words))
        else:
            self._runs.update(_shingles(words))
        self._names |= _distinctive(text)

    def withholds(self, role: str, text: str) -> bool:
        if not self.seen:
            return False
        if self.turn and role in {"assistant", "failure"} or transcripts.live_read("", text):
            return True
        words = _words(text)
        if any(run in self._runs for run in _shingles(words)):
            return True
        short = [run for run in self._runs if len(run) < _SHINGLE]
        if short and any(tuple(words[at:at + len(run)]) == run for run in short for at in range(len(words))):
            return True
        return len(_distinctive(text) & self._names) >= 2


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def _shingles(words: list[str]) -> Iterable[tuple[str, ...]]:
    return (tuple(words[at:at + _SHINGLE]) for at in range(len(words) - _SHINGLE + 1))


def _distinctive(text: str) -> set[str]:
    return {word for word in re.findall(r"[\w.:-]{5,}", text.casefold())
            if any(mark.isdigit() for mark in word) and any(mark.isalpha() for mark in word)}


# --- One log ----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Passage:
    """One entry, with the identity its native message has in every copy of it (a branch copies earlier messages)."""

    entry: Any
    native: str | None = None


@dataclass
class Reading:
    agent: str
    session: str
    path: Path
    end: int = 0
    digest: str = ""
    known_digest: str | None = None  # of the bytes before ``known_end``; None when no line ends there
    passages: list[Passage] = field(default_factory=list)
    natives: list[str] = field(default_factory=list)   # every message's own id, also when none may be kept
    known: set[str] = field(default_factory=set)   # receipts of saves that found the memory already there
    # Memories saved on purpose, by id: when that was answered, and "made" when it was new, "saved" when known already.
    saved: list[tuple[str, str, str]] = field(default_factory=list)
    folders: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    excluded: bool = False
    live: bool = False
    gaps: int = 0
    first_at: str | None = None
    last_at: str | None = None


def read(path: Path, *, known_end: int = 0,
         still_asked: Callable[[str, list], bool] | None = None) -> Reading:
    """Everything of the log that may be kept, up to its last complete line now.

    ``known_end``: how far an earlier read came, to tell an added-to log from a rewritten one. ``still_asked``:
    whether requests not to record this session, made at these times, still stand (the user can undo one that was
    read wrongly).
    """

    path = codex_store.canonical(path)
    codex = transcripts.is_codex_log(path)
    size = codex_store.status(path).st_size
    session = transcripts.Session(agent="codex" if codex else "claude-code", session_id=path.stem, path=path)
    interactive = True
    if codex:
        meta = transcripts._codex_meta(path)
        match = transcripts._CODEX_SESSION_ID.search(path.name)
        session.session_id = str(meta.get("id") or (match.group(1) if match else path.stem))
        session.cwd = meta.get("cwd") if isinstance(meta.get("cwd"), str) else None
        interactive = transcripts._interactive_codex(meta)
    reader = _Reader(path, session, codex)
    reader.still_asked = still_asked
    found = reader.found
    digest = hashlib.sha256()
    if known_end == 0:
        found.known_digest = digest.hexdigest()
    with codex_store.open_log(path) as stream:
        for raw in stream:
            if not raw.endswith(b"\n") or found.end >= size:
                break  # a last line without its end may still be being written
            start = found.end
            found.end += len(raw)
            digest.update(raw)
            if found.end == known_end:
                found.known_digest = digest.hexdigest()
            if interactive:
                reader.line(raw, start)
    found.digest = digest.hexdigest()
    found.session = session.session_id
    reader.finish()
    return found


class _Reader:
    def __init__(self, path: Path, session: transcripts.Session, codex: bool) -> None:
        self.path, self.session, self.codex = path, session, codex
        self.found = Reading(session.agent, session.session_id, path)
        self.pending: dict[str, tuple[str, dict[str, Any]]] = {}
        self.asked: list[str | None] = []   # when the user or the agent asked that the chat not be recorded
        self.still_asked: Callable[[str, list], bool] | None = None
        self.live = _LiveReads()
        self.live_calls: set[str] = set()
        self.saves: set[str] = set()
        self.failures = 0

    def line(self, raw: bytes, start: int) -> None:
        if self.codex and not any(mark in raw for mark in (
                b'"item_completed"', b'"turn_context"', b'_tool_call', b'"function_call')):
            return
        try:
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise ValueError("not a record")
        except ValueError:
            self.found.gaps += 1  # a damaged line: what it held is missing, the rest is not
            return
        if record.get("isSidechain") or record.get("isMeta"):
            return
        at = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None
        if isinstance(record.get("cwd"), str):
            self._folder(record["cwd"])
        try:
            (self._codex if self.codex else self._claude)(record, start, at)
        except (TypeError, AttributeError, KeyError):
            self.found.gaps += 1  # a record in a shape no version we know writes

    def finish(self) -> None:
        if self.session.cwd:
            self._folder(self.session.cwd)
        self.found.live = self.live.seen
        self.found.natives = list(dict.fromkeys(item.native for item in self.found.passages if item.native))
        self.found.excluded = bool(self.asked) and (
            self.still_asked is None or self.still_asked(self.session.session_id, self.asked))
        if self.found.excluded:
            self.found.passages = []

    def _folder(self, folder: str) -> None:
        if folder not in self.found.folders and len(self.found.folders) < 50:
            self.found.folders.append(folder)

    def _add(self, role: str, text: str, point: str, at: str | None, native: str | None = None) -> None:
        from .conversations import Entry

        if role in {"user", "assistant"} and at:
            self.found.first_at = self.found.first_at or at
            self.found.last_at = at
        self.found.passages.append(Passage(Entry(point, role, text, at), native))

    def _events(self, start: int, at: str | None, native: str | None, *, typed: bool = True) -> None:
        """What the shared log reader made of the record just consumed."""

        events, self.session.events = self.session.events, []
        for index, event in enumerate(events):
            if event.kind == "tool":
                if len(self.found.inputs) < 20_000:
                    self.found.inputs.append(event.text[:INPUT_CHARACTERS])
                continue
            if (event.kind == "user" or transcripts.is_delegated_task(event)) and asks_not_to_record(event.text):
                self.asked.append(at)
            if event.kind not in {"user", "assistant"}:
                continue
            if event.kind == "user":
                self.live.turn = False
            text = LIVE if self.live.withholds(event.kind, event.text) else event.text
            if event.kind == "user" and not typed and text != LIVE:
                text = NOT_TYPED + text
            self._add(event.kind, text, f"{start}:{index}", at, f"{native}:{index}" if native else None)

    def _failure(self, command: str, output: str, start: int, index: int, at: str | None) -> None:
        if self.failures >= FAILURES_KEPT or transcripts.past_conversations(command, output) or self.live.withholds("failure", f"{command}\n{output}"):
            return
        # Redacted before it is shortened: a secret cut in half would no longer look like one.
        command, output = " ".join(redact(command).split()), redact(output).strip()
        if len(command) > FAILURE_CHARACTERS:
            command = command[:FAILURE_CHARACTERS] + "…"
        if len(output) > FAILURE_CHARACTERS:
            output = "…" + output[-FAILURE_CHARACTERS:]
        self.failures += 1
        self._add("failure", f"Command failed: {command}\n{output}", f"{start}:{index}:failure", at)

    def _claude(self, record: dict[str, Any], start: int, at: str | None) -> None:
        kind = record.get("type")
        if kind not in {"user", "assistant"} and not (kind == "attachment" and transcripts.queued_words(record)):
            return
        copied = record.get("forkedFrom")
        native = copied.get("messageUuid") if isinstance(copied, dict) else record.get("uuid")
        native = f"claude-code:{native}" if isinstance(native, str) and native else None
        content = (record.get("message") or {}).get("content")
        blocks = [(index, block) for index, block in enumerate(content if isinstance(content, list) else [])
                  if isinstance(block, dict)]
        calls = {block.get("tool_use_id"): self.pending.get(str(block.get("tool_use_id")))
                 for _, block in blocks if block.get("type") == "tool_result"}
        if kind == "user":
            self._claude_results(blocks, calls, start, at)
        transcripts._consume(record, self.session, self.pending)
        self._events(start, at, native, typed=not _sent_by_an_agent(record))
        for _, block in blocks:
            if kind == "assistant" and block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                name = str(block.get("name") or "")
                if name == "mcp__knowitall2__sources" or transcripts.live_read(json.dumps(block.get("input"))):
                    self.live_calls.add(block["id"])
                    self.live.called()
                if name == "mcp__knowitall2__conversations" and _excludes(block.get("input")):
                    self.asked.append(at)
                if name == "mcp__knowitall2__remember":
                    self.saves.add(block["id"])

    def _claude_results(self, blocks: list, calls: dict, start: int, at: str | None) -> None:
        for index, block in blocks:
            if block.get("type") != "tool_result":
                continue
            ident = block.get("tool_use_id")
            output = transcripts._result_text(block.get("content"))
            if ident in self.live_calls or transcripts.live_read("", str(block.get("content"))):
                self.live_calls.discard(ident)
                self.live.showed(output)
                continue
            if ident in self.saves:
                self.saves.discard(ident)
                if not block.get("is_error"):
                    self._receipt(output, start, index, at)
                continue
            call = calls.get(ident)
            if (block.get("is_error") and call and call[0] in transcripts._SHELL_TOOLS and _EXIT_CODE.match(output)):
                self._failure(str(call[1].get("command") or ""), output, start, index, at)

    def _receipt(self, output: str, start: int, index: int, at: str | None) -> None:
        if match := _SAVED.match(output):
            point = f"{start}:{index}:receipt"
            if match[1] != "Saved":
                self.found.known.add(point)
            self.found.saved.append((match[2], at or "", "made" if match[1] == "Saved" else "saved"))
            self._add("receipt", match[2], point, at)

    def _codex(self, record: dict[str, Any], start: int, at: str | None) -> None:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if record.get("type") == "response_item" and payload.get("type") in _CODEX_CALLS:
            raw = json.dumps(payload, ensure_ascii=False)
            if transcripts.live_read(raw, raw) or "mcp__knowitall2__sources" in raw:
                if payload["type"].endswith("_output"):
                    self.live.showed(transcripts._codex_text(payload.get("output")))
                else:
                    self.live.called()
            return
        item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
        if record.get("type") == "event_msg" and payload.get("type") == "item_completed":
            self._codex_item(item, start, at)
        transcripts._consume_codex(record, self.session)
        # An item's own id; a short one ("item-3") names it only within its chat.
        ident = item.get("id")
        native = f"codex:{ident}" if isinstance(ident, str) and len(ident) >= 20 else None
        self._events(start, at, native)

    def _codex_item(self, item: dict[str, Any], start: int, at: str | None) -> None:
        kind = item.get("type")
        if kind not in {"CommandExecution", "McpToolCall"}:
            return
        result = item.get("result") if isinstance(item.get("result"), dict) else {}
        own = item.get("server") == "knowitall2"
        raw = json.dumps(item, ensure_ascii=False)
        if transcripts.live_read(raw, raw) or "mcp__knowitall2__sources" in raw or own and item.get("tool") == "sources":
            self.live.showed("\n".join(str(part) for part in (
                item.get("aggregated_output"), item.get("stdout"), transcripts._result_text(result.get("content")))
                if part))
            return
        if kind == "CommandExecution":
            code = item.get("exit_code")
            if isinstance(code, int) and code != 0:
                output = item.get("aggregated_output")
                if not isinstance(output, str):
                    output = "\n".join(part for part in (item.get("stdout"), item.get("stderr"))
                                       if isinstance(part, str))
                self._failure(transcripts._codex_command(item.get("command")), f"Exit code {code}\n{output}",
                              start, 0, at)
        elif own and item.get("tool") == "conversations" and _excludes(item.get("arguments")):
            self.asked.append(at)
        elif own and item.get("tool") == "remember" and not item.get("error") and not result.get("isError"):
            self._receipt(transcripts._result_text(result.get("content")), start, 0, at)
