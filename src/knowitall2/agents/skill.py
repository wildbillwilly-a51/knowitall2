"""The agent-neutral Skill installed for every supported agent."""

from __future__ import annotations

from .. import __version__
from ..paths import data_home

_UPDATE = """8. When the user asks to update KnowItAll2, run its update script with Python 3.12 or later: `python "%USERPROFILE%\\.knowitall2\\update.py"` on Windows (in PowerShell, `python "$env:USERPROFILE\\.knowitall2\\update.py"`), or `python3 ~/.knowitall2/update.py` on Linux. It downloads the new version and refreshes every agent's setup. Show the user its output, including anything under "What to do now". If the script is missing, follow the Updating section of `docs/install-for-agents.md` in the KnowItAll2 folder (usually `~/.knowitall2/app`)."""

SKILL_MARKDOWN = f"""---
name: knowitall2
description: Use KnowItAll2, the user's long-term memory for projects, systems, infrastructure, procedures, decisions, lessons, and rules. Use at the start of project work, before asking for a detail the user may have supplied, before deciding whether an existing deployment can be reused, before rediscovering established facts, and after establishing a durable fact worth keeping. Never use it to store secrets.
metadata:
  version: "{__version__}"
---

KnowItAll2 is available through MCP tools: `briefing`, `recall`, `remember`, `correct`, `forget`, `questions`, `answer`, `settle`, `learn`, and `pickup`.

1. At the start of work in a project, call `briefing` once with `project_path` set to the workspace root, unless a KnowItAll2 briefing is already in your context. Its "Also known here" list is a table of contents: headlines of what KnowItAll2 knows for the project and the systems it uses. Later in a chat, KnowItAll2 may add what is new since the briefing, or the table of contents of another project the chat moved to.
2. Before searching files, networks, or the user for something that may already be known, call `recall` with a few keywords, such as words from a headline in the table of contents, or a memory ID for its full details. That includes a tool's behavior or an error message you have seen before: before working around a shell or a program that misbehaves, recall its name and the error's words. The briefing's tool rules, and the rules KnowItAll2 adds after a command, say how commands behave on this computer. Use what it returns, and treat memories marked unverified as leads to check. Partial matches share only some of your keywords; check that they fit and retry with fewer keywords when needed. The default `all` scope covers this project and global memories; use the related project's `project_path` or `scope: everywhere` for its procedures. An empty lookup does not establish that a capability is absent. What KnowItAll2 knows about the project and the systems it uses is also in the `knowitall2-known/` folder at the project's root (its `README.md` lists the files): search it like any project file, use `recall` for anything else, and when KnowItAll2 points you to one of its files, read it. Do not edit the folder; it is rewritten from memory.
   - Search for the specific fact or decision before asking the user to repeat it or acting on a guess. Before proposing or creating another instance or service, search for the named site's existing deployment and prior decisions about reuse, even for a plan or dry run. Check the environment and date of what you find. If results only describe a lab or another site, look in the related project's scope or search everywhere before deciding what to set up.
3. When you establish something durable that would help a future session, such as a fact about a system, a procedure that worked, a decision, or a lesson from a failure, call `remember` with one self-contained statement. When the user tells you such a thing (a system, a method, how they want something done), save it right away. Either way, tell the user in one short line what was saved, so they never have to guess.
   - Set `source` to `user` only for the user's own words, `observed` for something confirmed by tool output, and otherwise `inferred`.
   - What the user decided or required for a project (how it must work) is a `decision` of that project. How the user personally likes to work is a `note` with the tag `preference`, in the user's own words, with the work it was about in `subjects`: said once, it is context for that kind of work, not a rule. KnowItAll2 notices when the user says it again in other chats. Save a `rule` only when the user explicitly asks for a standing one ("make that a rule", "from now on, always ..."), with their words in `rule_words`; otherwise it is saved as a preference.
   - A memory belongs to the current project by default, including the hosts and services the project runs. Use `scope: global` only for what several projects use: shared infrastructure and how to reach it, and general tool quirks.
   - When `remember` answers that the memory is close to one already known, and part of that one is now wrong or outdated, change that part with `correct`. When yours adds to it, call `remember` again with `replaces` and the whole combined text, and with `distinct: true` only when it says something different.
   - Memories marked "from a chat still in progress" were learned while their chat was going on, and may change when it ends; memories marked "another memory disagrees" are not settled yet. Treat both as leads.
   - Never include passwords, tokens, keys, or other secrets; record where a credential is kept instead.
4. When the user asks KnowItAll2 to learn from the session, call `learn` with `reason: asked`. When a task the user gave you is complete, call `learn` once with `reason: finished`, not after every step. It returns at once; KnowItAll2 also learns by itself after a commit and when a session ends, and shows the user what it learned.
5. For a directly checked change to a memory, use `correct` with its ID, each wrong or outdated passage (exactly as it stands there), what takes its place, and what you saw. The rest of the memory stays by itself, so do not write it all again. When checked edits make two conflicting memories agree in full, include the conflict task and the accepted memory's version in `correct` under `conflict`. Use `settle` to report a check without supplying edits. Save independent facts separately with `remember` and `distinct: true`. What the user said about a system gives way to what you observed; the user's rules, preferences, and decisions change only by the user's own words. If the user just asked you for the change, record their choice with `answer` as the reply says.
6. When the briefing says KnowItAll2 has a question about this project's memories, call `questions` once, at a natural point in the chat. Look into each question first (`recall` its memories, check the files they name), then ask the user in plain words with what you found and the answer you recommend. Record each choice with `answer`, and only a choice the user made: an answer counts as the user's own word. If the user does not answer, let it be; never raise KnowItAll2's questions in every turn.
7. A briefing or recall result may include an optional KnowItAll2 request with a task id such as `t-1a2b3c4d`: a check of which of two memories is right, or something to find out about a system. Help only when this session's work already shows the answer or one quick look-only check does, and never let it get in the way of the user's task or change anything to find out. Report with `settle`, and set `certain` to false when it is not settled.
{_UPDATE}
9. When the user asks you to go on with work another chat left unfinished ("pick up what Codex was doing on the export", "my last chat ran out of usage"), call `pickup` with their words, open the chat they mean, and read its log instead of asking them to explain the work again. Tell them in a few lines what you understood before you change anything. Use it for nothing else.
10. If KnowItAll2 is unavailable, continue normally. Never block a task on it.
"""


def skill_markdown() -> str:
    if (data_home() / "headless.profile").is_file():
        return SKILL_MARKDOWN.replace(_UPDATE, "8. This client is updated by replacing its container image.")
    return SKILL_MARKDOWN
