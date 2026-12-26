# Installing KnowItAll2: instructions for coding agents

You are a coding agent, such as Codex or Claude Code, and the user has asked you
to install KnowItAll2. Follow these steps in order.

This pre-release version runs from a Git clone of the repository. The
clone is required for the updater.

## Rules

- Run only the commands in this guide. Do not edit agent configuration files
  by hand, and do not download or run anything else.
- Show the user each command and get their approval before running it.
- If a command fails, show the user its message and stop. Do not work around
  the failure.
- KnowItAll2 changes only user-level settings that it owns: per agent, one MCP
  server entry, its session hooks, one Skill, and one marked section in the
  agent's global instructions (Claude Code's `CLAUDE.md`, Codex's
  `AGENTS.md`) that tells agents to read the briefing and look things up
  first. It keeps everything else in those files, with their line endings
  and indentation. During normal use, KnowItAll2 can also write searchable
  memory files into eligible Git projects. Tell the user about the
  [project knowledge files](testing.md#project-knowledge-files) and their controls
  before setting up the agents. Setup may write a short list in Claude Code's
  settings one item per line. Uninstalling removes what setup added. It can
  leave an empty settings section behind, remove a settings file that holds
  nothing else, or change the blank lines at the end of a file.

Each step gives a Windows (PowerShell) and a Linux (bash) form. Use the one for
this computer.

## 1. Check the prerequisites

This version supports Windows 10 and 11, and Linux.

On Windows, an installed profile with learning enabled uses one Windows task
for background learning, shared by all its configured agents. It checks at
sign-in and every ten minutes while the account is signed in. The learner
uses its ordinary start interval and call allowances. Setup, updates and
the Learning switch maintain the task. Turning learning off or uninstalling
the last agent removes it. Doctor shows the task's latest check and reports
registration or launch problems. Linux starts learning through the agents'
hooks and the app.

Windows (PowerShell):

```powershell
python --version
git --version
```

Linux (bash):

```bash
python3 --version
python3 -c "import sqlite3; sqlite3.connect(':memory:').execute('create virtual table t using fts5(x)')"
git --version
```

Python must be 3.12 or later, with SQLite full-text search (FTS5), which
python.org builds and current Linux distributions include. If Python is
missing or older, stop and ask the user to install Python 3.12 or later: from
python.org on Windows, or with the system package manager on Linux. Use the
same interpreter for every command below (`python` on Windows, `python3` on
Linux), because KnowItAll2 registers that exact interpreter with the agents.

## 2. Get KnowItAll2

Agents run KnowItAll2 from this folder, so use a location the user does not
edit. Clone the repository URL the user gave you.

Windows: use exactly this folder in the user profile, not `AppData`. Windows
redirects files that packaged desktop apps create under `AppData` into the
app's private storage, which other agents cannot see and which is deleted with
the app.

```powershell
git clone <repository-url> "$env:USERPROFILE\.knowitall2\app"
```

Linux:

```bash
git clone <repository-url> ~/.knowitall2/app
```

If that folder already exists from an earlier install, update it instead with
`git -C <folder> pull --ff-only`.

## 3. Register KnowItAll2 with the user's agents

Find which supported agents are installed:

- Codex uses the folder named by `CODEX_HOME`, or `~/.codex` if unset.
  Check whether that folder exists.
- Claude Code uses `CLAUDE_CONFIG_DIR` when set. Check that folder or
  its `.claude.json`. If unset, check `~/.claude/` or `~/.claude.json`.

Use the same config directory variables as the agents when running setup,
doctor, updates, or uninstall.

Set up every detected agent by default. If the user prefers to leave one
out, confirm which one to skip. For a local install, use `setup all --skip
claude-code`, for example. `setup --skip claude-code` records that choice in
an existing local or shared profile. Run `setup claude-code` to add it
later, with a fresh `--join-code <code>` if the profile is already shared.

Then ask where their memories should be kept:

- **On this computer** (the usual choice): run `setup all` below. To set up
  one agent explicitly, replace `all` with `codex` or `claude-code`.
  If an agent's settings block `setup all`, follow the error message or
  set up the other agent by name while you resolve it.
- **On a KnowItAll2 server the user already runs**, shared with their agents
  on other computers. Ask for the server's address (such as
  `https://kia.example.lan` or `http://192.168.1.20:4191`) and, for each
  detected agent being set up, a separate join code. Use the named setup
  command for each in turn. Tell the user how to make each code: open
  the server's page, sign in, and use **Add an agent**, once per agent.
  Claude Code and Codex on the same computer each need their own code, and
  a code works once, for 15 minutes. Add `--server <address> --join-code
  <code>` to the first agent's setup command and `--join-code <code>` to the
  next one's, for example `setup codex --server https://kia.example.lan
  --join-code ABCD-EFGH-JKLM-NPQR`.

  If setup says this computer already has memories, ask the user which they
  want and run the command again with that choice added:
  `--send-memories` adds them to the server's shared memory, and
  `--replace-memories` sets them aside (a backup is kept) and uses only the
  server's. If setup says the code or the server does not work, show the
  user its message; nothing was changed, so the command can be run again
  with a new code, or without the server to keep memories on this computer.

Run each line below as one command, exactly as it is, including the
`PYTHONPATH` part at its start: many agents start a new shell for every
command, so a setting made by an earlier command is gone. The other
`knowitall2` commands in this guide are run the same way, with the words
after `knowitall2` changed.

Windows (PowerShell):

```powershell
$env:PYTHONPATH="$env:USERPROFILE\.knowitall2\app\src"; python -P -m knowitall2 setup all
```

Linux (bash):

```bash
PYTHONPATH="$HOME/.knowitall2/app/src" python3 -P -m knowitall2 setup all
```

`setup` also installs the KnowItAll2 app, a local web page that shows what
KnowItAll2 knows and does: it adds a KnowItAll2 shortcut to the Start menu on
Windows, or to the applications menu on Linux, and an entry that starts the
app in the background when the user signs in, and starts it now. The app is
at http://127.0.0.1:4190/ in any browser on the computer, with no sign-in;
the user can bookmark it. Setting up a second
agent does not add it again. On Windows, a coding agent running inside a packaged
desktop app (such as the Claude desktop app) cannot add to the Start menu;
setup then puts the shortcut on the desktop, and the app adds itself to the
Start menu the first time the user opens it from there. If the user does not
want the shortcut, add `--no-app-shortcut`.

A running Claude Code can rewrite its settings file. If you are Claude Code,
tell the user to quit and reopen Claude Code after this step, then continue
with step 4 in the new session.

Codex runs a hook only after the user trusts it. After setting up Codex, tell
the user to start Codex, run `/hooks`, and trust the KnowItAll2 SessionStart,
Stop, UserPromptSubmit, and PostToolUse hooks once. Until then, Codex sessions
still reach KnowItAll2 through its tools, but do not get the automatic briefing, learning
after a commit, the messages about what was learned, or what is new since a
chat started.

On Windows, if setup says it did not add the KnowItAll2 session hooks, a
folder name in the path to Python or to the user's home has a character
(such as `'`, `&`, `$` or `%`) that PowerShell or cmd would read as part of
the command. Codex then works with KnowItAll2 through its tools only, as
above. Tell the user; do not edit `hooks.json` to work around it.

## 4. Verify

Windows (PowerShell):

```powershell
$env:PYTHONPATH="$env:USERPROFILE\.knowitall2\app\src"; python -P -m knowitall2 doctor
```

Linux (bash):

```bash
PYTHONPATH="$HOME/.knowitall2/app/src" python3 -P -m knowitall2 doctor
```

`OK` marks a successful check. `NOTE` gives information or an action to
review. An installed agent with no KnowItAll2 registration appears as
`setup is pending`, with commands to add it or record an intentional skip.
A skipped agent is labeled `setup skipped by choice`. If an agent's setup is
incomplete, Doctor shows which checks failed. To check only one agent in
full, add `--agent codex` or `--agent claude-code`.

For any `FAIL` line, show the user the failure and its `fix:` line if present.
If the Claude Code registration was
lost, ask the user to quit Claude Code, run the Claude Code setup command
from step 3 in a terminal, and then reopen Claude Code.

Until the user has trusted the Codex hooks with `/hooks`, the `Codex session
hook` line says `OK` and ends with "Codex runs the ... hooks once you trust
them with /hooks". Nothing is wrong: it is a reminder of the step above, and
the line says "trusted in Codex" once the user has done it.

Codex calls MCP tools, including KnowItAll2's, through its code mode. If a
Codex session says the tools are unavailable because `codex-code-mode-host`
is missing, Codex was installed without its companion programs, for example
as the bare `codex` binary on Linux. Ask the user to install Codex's full
package instead (its npm package or the `codex-package` release archive).

## 5. Finish

Tell the user:

- to start a new Codex session, or quit and reopen Claude Code, to load
  KnowItAll2, and in Codex to trust its hooks once with `/hooks`;
- that memories are stored in the `.knowitall2` folder in their home on this
  computer; when connected to a server, that folder holds this computer's
  copy of the shared memory, kept in step in the background, so KnowItAll2
  keeps working when the server cannot be reached;
- to save credential locations and keep credential values out of memories
  and shared logs. KnowItAll2 screens for recognized secrets. See
  [what leaves your computer](testing.md#what-leaves-your-computer);
- that it can also learn from Claude Code and Codex sessions in the
  background. This is off until the user agrees. Learning can send redacted
  excerpts from active or finished sessions and related stored memories to a
  model through Claude Code or Codex on the user's existing login.
  `learn --dry-run` lists sessions and planned calls, and `learn --enable` turns
  it on with whichever engine is installed (`--backend claude-cli` or `--backend codex-cli`
  chooses). Ask the user; do not enable it on their behalf.
- where to find the KnowItAll2 app, as setup reported it: in the Start menu
  or the applications menu, or on the desktop. It opens in a browser tab at
  http://127.0.0.1:4190/ (it works at once; bookmark it) and shows KnowItAll2's health, activity, memories, learning, and
  questions. It keeps running in the background.

## Updating

When the user asks to update KnowItAll2, run its update script:

```bash
python3 ~/.knowitall2/update.py
```

On Windows (PowerShell): `python "$env:USERPROFILE\.knowitall2\update.py"`.
Whichever `python` starts it, the script runs the update with the Python
KnowItAll2 was set up with (and says so), so the agents keep using that one.
The update starts at once; `--help` only describes it.

It downloads the new version, lists installed agents awaiting setup, and
refreshes the settings that are out of date for agents already set up. It
also refreshes the app's shortcut, runs the health checks, and prints what
changed and what the user needs to do. Show the user that output, above all anything under "What to do now".
While Codex is open, the script changes nothing in Codex's own settings; it
says when Codex must be closed and the update run again.

If `update.py` is missing (installs from before version 0.2.1), download the
new version first, then run the update:

```bash
git -C ~/.knowitall2/app pull --ff-only
PYTHONPATH="$HOME/.knowitall2/app/src" python3 -P -m knowitall2 update
```

On Windows (PowerShell):

```powershell
git -C "$env:USERPROFILE\.knowitall2\app" pull --ff-only
$env:PYTHONPATH="$env:USERPROFILE\.knowitall2\app\src"; python -P -m knowitall2 update
```

Each running agent session keeps the KnowItAll2 version it started with. Tell
the user to start new sessions, or quit and reopen the agent app, after an
update. A session started before an update that changed the memory store's
schema reports that the store was upgraded by a newer KnowItAll2; restarting
that session fixes it, and the memories are safe.

## Uninstalling

Remove KnowItAll2 from each agent, then the app's shortcut.

Windows (PowerShell):

```powershell
$env:PYTHONPATH="$env:USERPROFILE\.knowitall2\app\src"; python -P -m knowitall2 uninstall codex
$env:PYTHONPATH="$env:USERPROFILE\.knowitall2\app\src"; python -P -m knowitall2 uninstall claude-code
$env:PYTHONPATH="$env:USERPROFILE\.knowitall2\app\src"; python -P -m knowitall2 app --remove-shortcut
```

Linux (bash):

```bash
PYTHONPATH="$HOME/.knowitall2/app/src" python3 -P -m knowitall2 uninstall codex
PYTHONPATH="$HOME/.knowitall2/app/src" python3 -P -m knowitall2 uninstall claude-code
PYTHONPATH="$HOME/.knowitall2/app/src" python3 -P -m knowitall2 app --remove-shortcut
```

When the computer was connected to a KnowItAll2 server, uninstalling an
agent also removes its key here; uninstalling the last one disconnects the
computer and keeps its copy of the memory. Tell the user to remove those
agents on the server's page too.

## Connecting to a server later, or leaving it

Run these the same way as the commands in step 3: the `PYTHONPATH` part,
then `python -P -m knowitall2` (`python3 -P -m knowitall2` on Linux) and the
words shown after `knowitall2`.

`knowitall2 server status` shows whether this computer shares its memory
through a server and whether the server answers. `knowitall2 server connect
<agent> --server <address> --join-code <code>` connects an agent that is
already set up (with `--send-memories` or `--replace-memories` when setup
asks), and `knowitall2 server disconnect` keeps memory on this computer only
again, keeping its copy.

Uninstalling keeps the user's memories. To erase them, uninstall all configured
agents and remove the app shortcut as above. Sign out and back in (or restart)
so the background app has stopped, then delete the `.knowitall2` folder in the
user's home. Finish uninstalling first so KnowItAll2 can use its records to
remove managed knowledge files from projects.
