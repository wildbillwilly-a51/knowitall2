# KnowItAll2

An always-on memory for coding agents. KnowItAll2 remembers what your agents
learn about your projects, systems, and preferences, learns more as you work,
and gives Codex, Claude Code, and other MCP-capable agents the right context
when they need it, without you having to manage it.

> **Status:** pre-release, version 0.40.1. Source-available: free to install
> and use on your own computers; see [`NOTICE`](NOTICE). Testers: start with [`docs/testing.md`](docs/testing.md).

## Installing

Ask your coding agent to install it for you:

> Install KnowItAll2 from `<this repository's address>` by following
> `docs/install-for-agents.md`.

The agent checks the prerequisites, asks which agents to set up, and runs
KnowItAll2's own `setup` and `doctor` commands.

For Codex CLI and Claude Code together in a container, see the
[headless Docker client](docs/docker-client.md).

### Sharing memory between computers

Memory stays on your computer unless you choose otherwise. If you use agents
on more than one computer, you can run a KnowItAll2 server in Docker and
connect each agent to it with a one-time code from the server's page; see
[`docs/server.md`](docs/server.md). Each computer keeps its own copy, so
KnowItAll2 keeps working when the server is down.

### Connecting an AI application

An application that calls a model API can look up earlier work through the
server's **Other programs** interface. See the [integration guide and
runnable examples](docs/program-integration.md) before giving it access.

## What works today

- A local memory store with full-text search.
- An MCP server (`knowitall2 serve`) with ten tools:
  - `briefing`: the user's rules, the project's key points, and a table of
    contents: the headlines of everything else known for the project and the
    systems it uses, by system (current-state notes left out);
  - `recall`: keyword search across everything remembered, ranked by how much
    of the search a memory covers (rare words count more), with partial
    matches marked as such;
  - `remember`: save one durable fact, procedure, decision, lesson, or rule;
  - `correct`: change the wrong words of a memory, keeping the rest and its
    history;
  - `forget`: retire a memory that is wrong or no longer true (for something
    the user stated, KnowItAll2 asks the user instead);
  - `questions` and `answer`: the rare questions only the user can settle,
    in plain words, and the user's choices;
  - `settle`: an agent's report on an optional KnowItAll2 request, a quick
    look-only check of which of two memories is right, or something missing
    to find out;
  - `learn`: ask KnowItAll2 to learn from the current session now, such as
    when a task is finished;
  - `sources`: link an outside system so KnowItAll2 polls it (see Linked
    sources below);
  - `pickup`: when you ask an agent to go on with what another chat left
    unfinished, it finds that chat, in Claude Code or Codex, and says where
    its log is and how to read it. What the agent reads there goes to that
    agent's provider, as it was said.
- A `knowitall2` command with the same operations, plus `stats`, which reports
  memory activity and retrieval counts, and `move`, which files memories
  under the project they are about.
- The KnowItAll2 app, installed by `setup` in the Start menu or the
  applications menu (or `knowitall2 app`): a local dashboard that opens
  in a browser tab.
  - Home: what KnowItAll2 is, in one sentence; what needs the user; the
    loop of its work today in four stages (agents work, it learns, it
    remembers, agents look it up) that light up as things happen; a live feed
    in plain sentences; one real memory followed from the chat it came from
    to an agent that was given it; and the last two weeks. Enough for
    someone watching over the user's shoulder to follow; search words,
    memory text and error details stay behind "Details".
  - What it knows: a library of systems, projects, and practices with
    searchable guides and links to the original memories. Browse systems by
    area or in one directory, switch between lists and cards, and sort or
    filter entries. Search names, guide sections, or sources. Guides show
    related entries, how much is known, and where information is missing. "Tell
    KnowItAll2", and "Ask an agent to find these out": one agent, started
    right away in the system's project folder, reads files only (itself, so
    nothing is redacted first, and also while learning is off) and keeps an
    answer, as unverified, only if its quote is in the file it names and
    says what the answer says; what it cannot find waits for the agents
    that work with the system later.
    Each memory shows as a plain one-line summary, with the exact wording
    on request; filters by system, confirm, correct, forget, restore.
  - Inventory: an RMM-style list of every device, server, service and
    piece of software, with a record for each (identity, network, system,
    hardware, software and ports, how to reach it, recent changes), filled
    from the memories and from linked sources, each value with when it was
    true and where it came from. Projects have a record too: what each is
    for, where its code and site live, how it is deployed and reached, and
    tables of decisions, rules, systems it uses, how-tos and gotchas.
  - Questions: only what is still unclear or is the user's to decide, in
    plain words, with a "Not sure" choice.
  - Learning: what it just learned (and what it is learning right now), each
    run and every idea it considered, settings, Learn now, "Learn anyway" for
    a session that waited for the daily limit, and catching up on past
    sessions; and Activity.
  - The dashboard reads the live database and is reachable only from this
    computer. It starts at sign-in and keeps running after the tab closes.
- A background catalog, after learning: each memory gets a plain one-line
  summary and is filed under the system it is about; each system gets a
  plain summary and a list of what is missing. `knowitall2 catalog` runs it
  by hand (`--dry-run` shows what it would do).
- Linked sources: ask an agent to link a system that already knows your
  infrastructure or work (a monitoring server, vCenter, a firewall manager, a
  configuration backup server, GitLab, NetBox). The agent writes a recipe,
  data rather than code, saying what to read; KnowItAll2 then polls the
  system on its own, with read-only GET requests and no model, and keeps
  what it reports in the Inventory and in searches. Each credential is typed
  once or read at every poll from your password manager or an environment
  variable, set only by you in a terminal; agents never see it. See
  `docs/sources-design.md` and the example in `docs/recipes/`.
- What you say is context, not law. How you want something done, said in
  a chat, is kept as a preference with the work it was about; said again in
  three chats, it is a lasting preference that briefings show. A rule only
  when you say so ("make that a rule", "from now on"). Your rules,
  preferences, and decisions change only by your own words, a newer
  statement replacing an older one; what you said about a system gives way
  to what an agent observed.
- Questions are settled by whoever can: KnowItAll2 itself when the memories
  make the answer clear, then the next relevant agent (an optional,
  look-only check offered in its briefing or search results), and only then
  the user: in a chat about that project, at most two at a time and in at
  most two chats. One no one answers closes after 30 days, changing
  nothing.
- An activity journal of everything KnowItAll2 does: briefings, recalls,
  saves, removals, questions and answers, each learning run with every
  candidate memory and why it was kept or rejected, maintenance changes, and
  problems. `knowitall2 activity` shows it (`--problems` for failures); entries
  are kept for 90 days, redacted like everything else.
- `knowitall2 setup all` registers KnowItAll2 for all detected agents on a
  local profile. Use `setup codex` or `setup claude-code` for one agent,
  including when using separate server join codes. Use `setup --skip <agent>`
  to intentionally skip an agent. Setup, `doctor`, and `uninstall` use
  only settings that KnowItAll2 owns and keep the rest of each file, with its
  line endings and indentation. Uninstalling removes what setup added and
  records the agent as skipped. It can leave an empty settings section behind
  or change the blank lines at the end of a file.
- Project identity from Git, so moved and cloned copies share their memories.
- Searchable text copies of memories are written to `knowitall2-known/` in
  eligible Git projects by default, even with learning off. See
  [project knowledge files](docs/testing.md#project-knowledge-files) for
  what they contain and how to turn them off.
- Secret screening: save where credentials are kept. KnowItAll2 screens for
  recognized secrets when saving memories and redacts recognized secrets
  from learning excerpts. Keep credentials and confidential material out of
  what you ask it to remember. See [what leaves your computer](docs/testing.md#what-leaves-your-computer).
- Conversation history, off unless you turn it on: a screened record on this
  computer of what you and your agents said in Claude Code and Codex, which
  agents can search, with the passages your memories came from.
  `knowitall2 conversations on` (or the app, under Learning) first says what
  is kept, where, for how long and who can read it. `list`, `search`, `show`,
  `sources`, `limits`, `off` and `delete` do the rest; `delete` first shows
  what would go. Say "don't record this chat" to keep one out; `include`
  undoes that if it was misread.
- Learning from Claude Code and Codex session logs:
  - `knowitall2 learn --dry-run` lists sessions and planned calls.
    `knowitall2 learn --show <session>` displays the redacted session
    excerpts without calling a model;
  - `--enable` turns learning on. The default uses the Claude Code or Codex
    engine on your computer with your existing login and no access to tools.
    `--backend claude-cli|codex-cli` chooses the main engine.
  - **Learning → AI helpers** is optional and off on new clients. Set
    **Quick learning** and **Catalog filing** independently to the agent,
    GPT-5.6 Luna, GPT-5.6 Terra or GPT-6 Luna. Each model has its own effort
    setting. New preferences start with GPT-5.6 Luna at high for both jobs.
    Existing configured routes keep their models, medium effort and fallback.
    **Save helpers** saves just this card. The main Learning switch is separate.
    Switching helpers off preserves preferences and restores normal routing.
  - On Windows, save the OpenAI key in the local dashboard under the Windows
    user who runs learning. Windows protects it with current-user DPAPI.
    **Test connection** counts synthetic input tokens on the selected models.
    It sends no chat and does not test generation. The mounted file named by
    `KNOWITALL2_OPENAI_API_KEY_FILE` takes precedence, then
    `KNOWITALL2_OPENAI_API_KEY`, then the Windows key. A missing or unreadable
    configured file blocks API use. **Remove saved key** affects only the
    Windows key. For headless clients see [Docker setup](docs/docker-client.md).
  - Choose a **Monthly API limit** of $1 to $100 in whole dollars. Quick
    learning and filing share one limit per client data home. It renews at
    00:00 UTC on the first day of each month, with no carryover. Existing
    allowance amounts become monthly limits. Only this month's receipts
    count, including those from before the upgrade. Turning helpers off
    and back on keeps the same balance.
  - The client reserves the estimated maximum before generation because it
    learns the payer afterward. A confirmed complimentary call releases the
    full reservation. Developer and unknown payers count at estimated usage.
    Missing receipts hold the reservation until settled or the month ends.
    Calls belong to the month they started. With too little room for a call,
    the fallback setting applies even if the call might have been free.
    The meter cannot distinguish credits from charges to a payment method
    or see spending by other clients.
  - New configurations use the original agent when the helper cannot start,
    including a missing key, exhausted budget or explicit provider rejection.
    Choose **Wait** to disable fallback. After an ambiguous dispatch, invalid
    reply or incomplete generation there is no second generation for that
    attempt. A later filing run can retry. Final review covers quick work.
    While helpers are active, final review waits for the agent that handled
    the original chat. Profiles, questions and tidy-up stay with the installed
    agents.
  - **Helper usage over seven days** separates API tokens, gross estimates,
    payer labels, failures and fallbacks by task. A successful API result
    represents one estimated native call avoided. When enabled, the client
    samples the prior 14 days of successful native receipts for each agent and
    task. With at least three receipts, the median times successful helper
    calls estimates native tokens avoided. Actual subscription savings vary.
  - `--start-from-now <agent>` treats an agent's existing sessions as already
    read, for history that is already captured elsewhere, and
    `--catch-up [FOLDER]` (`--since`, `--estimate`) learns from such sessions
    after all, by project folder;
  - a plain `knowitall2 learn` run extracts labeled memories. Each call also
    sees the related memories already known, so repeats are skipped and
    updates replace older memories. Weaker evidence never overwrites a stronger
    memory, and never your own statements: KnowItAll2 asks you instead.
  - Background final review serves quiet chats with the oldest unfinished
    work first. A chat can resume without losing its place when it next goes
    quiet. When a recent sweep finds a chat waiting at least 36 hours, the
    next active Codex or Claude chat can relay the warning and its next step.
- Ranking that prefers recently confirmed memories; your own statements never
  fade.
- Background maintenance after each learning run:
  - With normal chat routing on, shared tidy-up follows the agent you most
    recently messaged on this computer. If both received prompts in the past
    90 minutes, the most recent available one goes first. The main engine
    breaks a tie. If none of those agents can run, tidy-up waits. After
    90 quiet minutes, the main engine handles it again. A switch takes
    effect at the next maintenance turn. Check `knowitall2 learn --status`
    or **Learning → Who does the learning**.
  - The prompt hook keeps just the last prompt time per agent here. The
    computer holding the shared maintenance turn uses its own activity.
    Learning stays off until enabled. Switching never changes the API
    settings, adds calls to the daily allowances or authorizes learning
    another agent's waiting chats. Explicit single-engine routing stays
    in effect unless an API helper requires original-agent review.
  - reviews groups of related memories that changed since their last review;
  - merges duplicates, replaces outdated memories, and retires temporary
    status, under the same evidence rules as learning;
  - never rewrites or deletes: `knowitall2 history` shows every removal and
    `knowitall2 restore <id>` brings one back;
  - `knowitall2 maintain --dry-run` shows what would be reviewed.
  - `knowitall2 doctor` shows ready reviews, records waiting to batch, and
    ordinary and reserve usage. Intake counts cover versions observed between
    queue scans. The first scan establishes the baseline. The existing Problems
    log warns when ready work ages or grows while ordinary capacity is full.
  - The next active Codex or Claude chat can relay maintenance and sustained
    sync warnings from its local KnowItAll2 profile. The notice explains the
    impact and gives the agent a read-only diagnostic or an action to discuss.
    Each incident is delivered once, with one update if maintenance becomes
    blocked. A recovery goes back to the chat that received the latest notice.
  - `knowitall2 maintain --reserve --max-calls 4` uses a separate rolling
    catch-up allowance on the designated computer. To enable it, set
    `maintenance_reserve_owner` (the computer's hostname),
    `maintenance_reserve_calls_per_day`, and `maintenance_reserve_calls_per_week`
    in the `learning` section of the local KnowItAll2 `config.json`. Both call
    caps default to zero. Use `--backend codex-cli` or `--backend claude-cli`
    to select a backend for one run. Reserve runs process ready first reviews
    and targeted rechecks. Their charges leave the ordinary allowance available.
- `knowitall2 learn --documents [PROJECT]` learns from what projects keep in
  writing: state files, summaries, handoffs, and Claude Code's own notes, the
  most useful first, about two or three calls a project; unchanged
  documents are not read again. `--estimate` shows the calls first. What a
  document says is kept as unverified and belongs to its project.
- `knowitall2 import <file>` brings in memories from another system, in the
  JSON Lines format described in [`docs/import-format.md`](docs/import-format.md);
  `--dry-run` shows each line's outcome first.
- Learning at the moments work happens, when learning is on:
  - when a turn ends with a commit in it (a shell command that ran
    `git commit`, cherry-pick, or revert and did not fail), when a Claude
    Code session ends, or when an agent calls the `learn` tool because the
    user asked or a task finished;
  - it learns that session right away, with no daily limit (the limit holds
    back only background learning), and files what it learns under the
    project the work was in, which may not be the chat's folder;
  - Small batches of system filing after work can wait up to 30 minutes
    before becoming due. A full batch can go immediately. An eligible
    background sweep can flush an overdue batch when no more work arrives.
    Direct recall can find the saved memories while filing waits.
  - it learns even while the session is still active, in a
    separate process, so the agent never waits;
  - the user is told in the session itself (a message the agent does not
    read, so it costs no tokens) what was learned, turned down, or already
    known, or why nothing could be learned yet; news of a session that
    ended is shown by the next session in the same folder;
  - sessions that ended without any of those are still learned a while
    after they go quiet.
- A short section in each agent's global instructions (Claude Code's
  `CLAUDE.md`, Codex's `AGENTS.md`), installed by `setup` and removed by
  `uninstall`: agents read the briefing when they orient themselves, and
  look things up before working them out again.
- Session hooks for Claude Code and for Codex, installed by `setup`:
  - at session start: the briefing, news of learning, and the regular pass
    over finished sessions, detached and throttled;
  - when the user sends a message: the headlines of what KnowItAll2 learned
    since the chat started (at most three), and, when the chat starts
    working in another project, that project's table of contents, once;
  - at the end of each turn: learning after a commit, and news of learning;
  - at the end of a Claude Code session (Codex has no such hook): learning
    the rest of the session;
  - never delay or block a session;
  - in Codex, run once you trust them with `/hooks`.

## Requirements

- Windows 10 or 11, or Linux, with Git.
- Python 3.12 or later with SQLite FTS5, which python.org builds and current
  Linux distributions include.

## Development

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests
python -m knowitall2 --version
```

On Linux, the same commands run with `export PYTHONPATH=src` and `python3`.

The [public workflow](.github/workflows/verify.yml) runs the unit suite on
Windows and Linux with Python 3.12 and builds the server image on Linux.
These checks use test fixtures. A live agent sign-in or deployment requires
separate verification.

Data lives in `~/.knowitall2` (`%USERPROFILE%\.knowitall2` on Windows) unless
`KNOWITALL2_HOME` is set.

## License

Source-available, not open source: you may install and use KnowItAll2 free
of charge on your own computers, under the terms in [`NOTICE`](NOTICE).
