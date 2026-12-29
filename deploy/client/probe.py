"""Runs inside smoke.py's isolated client, never on a host profile."""

import json
import os
import shlex
import subprocess
import time
import tomllib
from pathlib import Path

if os.environ.get("KIA_SYNTHETIC_PROBE") != "1" or os.getuid() == 0:
    raise RuntimeError("Run only inside smoke.py")
for cli in ("claude", "codex"):
    result = subprocess.run([cli, "mcp", "get", "knowitall2"], capture_output=True, timeout=20)
    assert not result.returncode and b"knowitall2" in result.stdout, cli

codex = tomllib.loads(Path(".codex/config.toml").read_text())["mcp_servers"]
claude = json.loads(Path(".claude.json").read_text())["mcpServers"]
for name, servers, path in (("codex", codex, ".codex/hooks.json"),
                            ("claude-code", claude, ".claude/settings.json")):
    config = servers["knowitall2"]
    messages = [
        ("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": name, "version": "1"}}),
        ("notifications/initialized", {}),
        ("tools/list", {}),
        ("tools/call", {"name": "briefing", "arguments": {}}),
        ("tools/call", {"name": "recall", "arguments": {"query": "Violetwood"}}),
    ]
    wire = "".join(json.dumps({"jsonrpc": "2.0", "method": method, "params": params,
                               **({} if i == 1 else {"id": i})}) + "\n"
                   for i, (method, params) in enumerate(messages))
    process = subprocess.run([config["command"], *config["args"]], env=os.environ | config.get("env", {}),
                             input=wire, text=True, capture_output=True, timeout=20, check=True)
    replies = {reply["id"]: reply["result"] for reply in map(json.loads, process.stdout.splitlines())
               if "id" in reply}
    assert "container image" in replies[0]["instructions"]
    assert any(tool["name"] == "briefing" for tool in replies[2]["tools"])
    for i in (3, 4):
        assert not replies[i].get("isError") and "Violetwood" in replies[i]["content"][0]["text"]
    groups = json.loads(Path(path).read_text())["hooks"]["SessionStart"]
    hook, = [h for group in groups for h in group["hooks"]]
    output = subprocess.check_output(shlex.split(hook["command"]) + hook.get("args", []), timeout=15,
                                     input=json.dumps({"cwd": os.getcwd()}).encode())
    assert b"Violetwood" in output

# Exercise Codex's own MCP client, without submitting a turn to a provider.
with subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                      stderr=subprocess.DEVNULL, text=True) as rpc:
    def request(method, params):
        print(json.dumps({"method": method, "id": 1, "params": params}), file=rpc.stdin, flush=True)
        for line in rpc.stdout:
            reply = json.loads(line)
            if reply.get("id") == 1:
                assert "result" in reply, method
                return reply["result"]
        raise AssertionError(method)

    try:
        request("initialize", {"clientInfo": {"name": "fixture", "version": "1"},
                               "capabilities": {"experimentalApi": True}})
        print(json.dumps({"method": "initialized"}), file=rpc.stdin, flush=True)
        thread = request("thread/start", {"ephemeral": True})["thread"]["id"]
        for tool, args in (("briefing", {}), ("recall", {"query": "Violetwood"})):
            result = request("mcpServer/tool/call", {"threadId": thread, "server": "knowitall2",
                                                     "tool": tool, "arguments": args})
            assert "Violetwood" in json.dumps(result)
    finally:
        rpc.terminate()

# Claude Code's stream-json control channel can discover tools without a model turn.

with subprocess.Popen(["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                       "--verbose"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                      text=True) as rpc:
    try:
        for i in range(16):
            kind = "mcp_status" if i else "initialize"
            print(json.dumps({"type": "control_request", "request_id": str(i), "request": {"subtype": kind}}),
                  file=rpc.stdin, flush=True)
            for line in rpc.stdout:
                reply = json.loads(line)
                if reply.get("type") == "control_response" and reply["response"]["request_id"] == str(i):
                    break
            else:
                raise AssertionError("Claude Code control channel ended")
            servers = reply["response"]["response"].get("mcpServers", [])
            if any(s["name"] == "knowitall2" and s["status"] == "connected"
                   and {"briefing", "recall"} <= {t["name"] for t in s["tools"]} for s in servers):
                break
            time.sleep(.5)
        else:
            raise AssertionError("Claude Code did not discover the tools")
    finally:
        rpc.terminate()
