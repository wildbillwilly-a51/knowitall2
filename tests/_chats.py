"""Synthetic Claude Code and Codex logs for the conversation history tests. Nothing here is from a real chat."""

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)


def at(minutes: float) -> str:
    return (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def touched(path: Path, minute: float) -> None:
    """The file's time is the chat's, not the test run's."""

    moment = (NOW + timedelta(minutes=minute)).timestamp()
    os.utime(path, (moment, moment))


class ClaudeChat:
    agent = "claude-code"

    def __init__(self, root: Path, session: str | None = None, *, folder: str = "C--work-demo", cwd: str = "C:/work/demo",
                 start: float = 0) -> None:
        self.session = session or str(uuid.uuid4())
        self.path = root / "claude" / "projects" / folder / f"{self.session}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cwd, self.minute, self.rows = cwd, start, []

    def record(self, kind: str, content, **extra) -> dict:
        self.minute += 1
        row = {"type": kind, "sessionId": self.session, "uuid": str(uuid.uuid4()), "timestamp": at(self.minute),
               "cwd": self.cwd, "entrypoint": "cli", "message": {"role": kind, "content": content}, **extra}
        self.rows.append(row)
        with self.path.open("ab") as stream:
            stream.write(json.dumps(row).encode() + b"\n")
        touched(self.path, self.minute)
        return row

    def user(self, text: str, **extra) -> dict:
        return self.record("user", text, **extra)

    def queues(self, text, *, origin: str = "human", mode: str = "prompt", **extra) -> dict:
        """Sent while the agent was working: Claude Code logs it as an attachment."""

        return self.record("attachment", None, attachment={
            "type": "queued_command", "prompt": text, "commandMode": mode, "origin": {"kind": origin}, **extra})

    def says(self, text: str) -> dict:
        return self.record("assistant", [{"type": "text", "text": text}])

    def tool(self, name: str, arguments: dict, output: str, *, error: bool = False) -> None:
        ident = "toolu_" + uuid.uuid4().hex[:20]
        self.record("assistant", [{"type": "tool_use", "id": ident, "name": name, "input": arguments}])
        self.record("user", [{"type": "tool_result", "tool_use_id": ident, "content": output, "is_error": error}])

    def runs(self, command: str, output: str = "", *, code: int = 0) -> None:
        self.tool("Bash", {"command": command}, f"Exit code {code}\n{output}" if code else output, error=bool(code))

    def saves(self, memory: str, text: str = "a fact") -> None:
        self.tool("mcp__knowitall2__remember", {"text": text}, f"Saved [{memory}] ({text})")

    def branch(self, root: Path, upto: int, session: str | None = None) -> "ClaudeChat":
        """A forked session: the earlier messages copied, with where they came from."""

        fork = ClaudeChat(root, session, start=self.minute)
        with fork.path.open("ab") as stream:
            for row in self.rows[:upto]:
                copy = {**row, "sessionId": fork.session, "uuid": str(uuid.uuid4()),
                        "forkedFrom": {"sessionId": self.session, "messageUuid": row["uuid"]}}
                fork.rows.append(copy)
                stream.write(json.dumps(copy).encode() + b"\n")
        touched(fork.path, fork.minute)
        return fork


class CodexChat:
    agent = "codex"

    def __init__(self, root: Path, session: str | None = None, *, cwd: str = "C:/work/demo", source="vscode",
                 start: float = 0) -> None:
        self.session = session or str(uuid.uuid4())
        self.home = root / "codex"
        self.path = self.home / "sessions" / "2026" / "12" / "24" / f"rollout-2026-12-24T12-00-00-{self.session}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.minute = start
        self.write("session_meta", {"id": self.session, "cwd": cwd, "source": source})

    def write(self, kind: str, payload: dict) -> None:
        self.minute += 1
        with self.path.open("ab") as stream:
            stream.write(json.dumps({"timestamp": at(self.minute), "type": kind, "payload": payload}).encode() + b"\n")
        touched(self.path, self.minute)

    def item(self, item: dict) -> None:
        self.write("event_msg", {"type": "item_completed", "item": {"id": str(uuid.uuid4()), **item}})

    def user(self, text: str) -> None:
        self.item({"type": "UserMessage", "content": [{"type": "text", "text": text}]})

    def says(self, text: str) -> None:
        self.item({"type": "AgentMessage", "content": [{"type": "Text", "text": text}]})

    def runs(self, command: str, output: str = "", *, code: int = 0) -> None:
        self.item({"type": "CommandExecution", "command": ["pwsh", "-Command", command], "status": "completed",
                   "aggregated_output": output, "exit_code": code})

    def saves(self, memory: str, text: str = "a fact") -> None:
        self.item({"type": "McpToolCall", "server": "knowitall2", "tool": "remember", "arguments": {"text": text},
                   "result": {"content": [{"type": "text", "text": f"Saved [{memory}] ({text})"}]}})
