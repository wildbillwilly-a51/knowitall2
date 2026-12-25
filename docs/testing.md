# Testing KnowItAll2

Thank you for testing KnowItAll2. This guide covers what it does, what to
try, what data leaves your computer, and how to report problems.

KnowItAll2 is a pre-release, free to install and use on your own computers;
see [NOTICE](../NOTICE).

## What it does

KnowItAll2 gives your coding agents (Claude Code and Codex) a shared,
long-term memory:

- **At the start of each session,** the agent gets a short briefing: your
  rules, the project's key points, and a list of everything else known for
  the project and the systems it uses, so it knows what to look up. In a
  chat that stays open, it hears about what KnowItAll2 learns later, and
  about another project when the chat starts working there.
- **While working,** the agent can `recall` what was learned before, such as a
  host, a procedure, a past decision, or where a credential is kept, and can
  `remember` new durable facts.
- **If you turn learning on,** KnowItAll2 also learns as you work: when a
  turn ends with a commit, when a Claude Code session ends, or when you ask
  your agent to learn, right away and filed under the project the work was
  in. It tells you in the session what it learned, and it
  keeps its memory tidy on its own. Sessions that ended without any of those
  are learned a while after they go quiet.

## Before you start

- Windows 10 or 11, or Linux, with Python 3.12 or later and Git.
- Claude Code, Codex, or both. On Codex, KnowItAll2's tools are called
  through Codex's code mode, so install Codex's full package: its npm package,
  or the `codex-package` release archive on Linux.
- The repository's address. The public repository needs no sign-in; a
  private copy needs a way for Git to sign in to it (a credential manager
  or a personal access token).

## Installing

Ask your coding agent:

> Install KnowItAll2 from `<this repository's address>` by following
> `docs/install-for-agents.md`.

The agent follows the [installation guide](install-for-agents.md), clones
KnowItAll2 into `.knowitall2/app` in your home folder, and sets it up for the
agents you choose. Afterwards:

- quit and reopen Claude Code;
- in Codex, run `/hooks` once and trust the KnowItAll2 SessionStart, Stop,
  UserPromptSubmit, and PostToolUse hooks. Close Codex before running an update
  that needs to refresh its hooks; doctor verifies the after-command hook.

## What leaves your computer

- **Your memories** are stored in `.knowitall2` in your home folder. If you
  connect to [a server you run](server.md), it keeps a shared copy. Connected
  computers also send dashboard reports with their hostnames, operating
  systems, health and problem messages, and recent activity.
- **Conversation history is off until you turn it on.** It stays on this
  computer, in `.knowitall2/history`. What an agent looks up in it becomes
  part of that agent's chat, and so reaches its provider.
- **When you ask an agent to pick up another chat's work,** it reads that
  chat's own log, and nothing is redacted first. What it reads reaches its
  provider: a Claude Code chat picked up in Codex goes to OpenAI, and the
  other way round to Anthropic. It only happens when you ask.
- **Searchable copies of memories** are created inside eligible Git projects
  by default. See [project knowledge files](#project-knowledge-files) for
  what those files contain and how to disable them.
- **Learning is off until you turn it on.** It uses Claude Code or Codex on
  your computer and your existing account. A learning request can include
  redacted excerpts from active or finished sessions and relevant memories
  already stored. Excerpts can contain messages, replies, commands and their
  output. KnowItAll2 screens memories for recognized secrets and redacts
  recognized secrets from learning excerpts. Screening can miss sensitive
  details and unfamiliar credential formats.
  - `knowitall2 learn --dry-run` lists sessions and planned calls. Use the
    [terminal command format](#running-commands-in-a-terminal) below.
  - `knowitall2 learn --show <session>` displays the redacted session excerpts.
    The live request can also include instructions and stored context.
- **"Ask an agent to find these out"** in the app is its own consent: it
  runs only when you press it, and also while learning is off. It starts one
  agent on the same engine and account in the system's project folder, and
  that agent reads the files itself, so nothing it reads is redacted first.
  It changes nothing and is asked to stay in that folder. KnowItAll2 uses
  Claude Code's restricted mode when the installed executable advertises
  `--restricted`. Without that capability, Claude Code can read outside the
  project. The Codex read-only sandbox can allow reads outside it too. What
  the agent finds is kept as unverified.

## Project knowledge files

KnowItAll2 writes searchable plain-text copies of relevant memories under
`knowitall2-known/` at the root of eligible Git projects. These can include
project, system, and general memories, including relevant memories synced
from another computer. They are enabled by default, even with learning off.

KnowItAll2 manages local Git exclusions and may add a project `.ignore`
file so search tools can find the exports. Git exclusions help keep the
files out of ordinary commits. KnowItAll2 checks common cloud-sync
locations and certain npm and Docker packaging configurations before
writing. The files can contain private project details. Backups, archives,
other sync tools, and manual copies can include them.

Use the [terminal command format](#running-commands-in-a-terminal) below
with these commands:

| Command | Effect |
| --- | --- |
| `known --list` | Show export locations and settings. |
| `known --off` | Disable exports on this computer and remove the files KnowItAll2 manages. |
| `known --off --project <folder>` | Disable exports and remove managed files for one Git checkout. |

Turning off exports leaves the memory database, backups, server copies,
and previously copied files in place. Finish uninstalling before deleting
the data folder so KnowItAll2 can use its export records to clean up
project folders. Resolve any reported cleanup failures before deleting
the data folder.

## Learning allowances

These defaults apply on each computer. Usage limits on your Claude Code or
Codex account apply independently.

| Activity | Default allowance |
| --- | --- |
| Background learning from quiet sessions and ordinary catch-up | 10 calls per run, 100 per rolling 24 hours |
| Background memory maintenance | 8 calls per rolling 24 hours |
| Background cataloging | 2 calls per rolling 24 hours |
| Background command-related upkeep | 2 calls per rolling 24 hours |
| Maintenance reserve | Off until configured |

Learning triggered by your work, such as a commit, a Claude Code session
ending, or an explicit request to learn, runs outside the background
allowance. By default, KnowItAll2 prefers the engine that ran the session.
It can send learning context through the other provider's account if the
preferred engine is unavailable, signed out, or paused by a provider usage
limit. A session waits if neither can run.

## What to try

1. Start a session in one of your projects. Ask the agent what KnowItAll2
   told it at the start.
2. Tell the agent something durable, for example where a service runs or
   where a credential is kept, and ask it to remember it. Then, in another
   project or a new session, ask about it.
3. Give it a rule in your own words, for example "from now on, always run
   the tests before committing". Check that later sessions start with it.
4. Optionally, preview learning with `knowitall2 learn --dry-run`, then turn
   it on with `knowitall2 learn --enable`, or in the app's Learning screen.
   Then commit something, or ask the agent to have KnowItAll2 learn from the
   session. When the turn ends, the session says what KnowItAll2 is learning;
   when your next turn ends, it says what was learned.
5. Open the KnowItAll2 app from its shortcut, which the install added to
   the Start menu or applications menu (or, on Windows, to the desktop
   until you first open it), or with `knowitall2 app`. It shows:
   - **Home:** what needs you, the four stages of its work today lighting
     up as things happen, a live feed in plain words, one memory followed
     from its chat to an agent that was given it, and the last two weeks;
   - **What it knows:** one search over every memory, and every system and
     project, what is known about it,
     what is missing, and ways to fill the gaps: tell KnowItAll2 yourself,
     or press "Ask an agent to find these out" and watch one agent look in
     the project's files (it changes nothing, and takes a minute or two);
     each memory in one sentence, with the exact wording on request;
     confirm, correct, forget, and restore;
   - **Questions:** only what is still unclear or yours to decide;
   - **Learning:** what it just learned, each run, every idea it considered
     and why it was or was not kept, settings, Learn now, and catching up on
     past sessions;
   - **Activity:** everything it did, newest first, including problems.

   The app opens in a browser tab and is reachable only from your own computer.
   Its background process starts at sign-in and keeps running after the tab
   closes. In a terminal, `knowitall2 stats` and
   `knowitall2 activity` show the same information.

## Running commands in a terminal

KnowItAll2 runs from its clone. Run each `knowitall2` command
as one line that sets `PYTHONPATH` and starts Python, as in the install
guide, for example:

```bash
PYTHONPATH="$HOME/.knowitall2/app/src" python3 -P -m knowitall2 stats
```

On Windows (PowerShell):

```powershell
$env:PYTHONPATH="$env:USERPROFILE\.knowitall2\app\src"; python -P -m knowitall2 stats
```

`doctor` checks the installation and each agent you set up (add
`--agent codex` or `--agent claude-code` for one only). `FAIL` indicates a
failed check. `NOTE` gives information or an optional action. Use a
`fix:` line when provided.
Until you trust the Codex hooks with `/hooks`, its Codex hook line is `OK`
and reminds you to trust them.

## Reporting problems

For ordinary bugs, open an issue in the repository you installed from.
Report security problems and suspected data disclosures through the
[private reporting channel](../SECURITY.md). Include the following in a bug report.

- what you did, what you expected, and what happened;
- relevant excerpts from `knowitall2 doctor` or `knowitall2 activity --problems`
  (run as shown above);
- your operating system, your Claude Code or Codex version, and the
  KnowItAll2 commit shown by `git -C ~/.knowitall2/app rev-parse --short HEAD`
  (use `git -C "$env:USERPROFILE\.knowitall2\app" rev-parse --short HEAD` in PowerShell).

Review diagnostic excerpts before posting. Remove credentials, account
details, project paths, server addresses, and private session content.

## Updating

New versions go in by themselves: KnowItAll2 looks for one every six hours.
Home in the app shows whether yours is up to date, and **Ask me first** there
makes new versions wait until you choose **Update now**.

You can also tell your coding agent "update KnowItAll2".
It runs KnowItAll2's update script, which downloads the new version,
refreshes every agent's setup, and tells you what changed and anything you
need to do, such as starting new sessions.

You can also run the script yourself: `python3 ~/.knowitall2/update.py` on
Linux, or `python "$env:USERPROFILE\.knowitall2\update.py"` in PowerShell.

## Uninstalling

Run, on Linux:

```bash
PYTHONPATH="$HOME/.knowitall2/app/src" python3 -P -m knowitall2 uninstall claude-code
PYTHONPATH="$HOME/.knowitall2/app/src" python3 -P -m knowitall2 uninstall codex
PYTHONPATH="$HOME/.knowitall2/app/src" python3 -P -m knowitall2 app --remove-shortcut
```

On Windows (PowerShell):

```powershell
$env:PYTHONPATH="$env:USERPROFILE\.knowitall2\app\src"; python -P -m knowitall2 uninstall claude-code
$env:PYTHONPATH="$env:USERPROFILE\.knowitall2\app\src"; python -P -m knowitall2 uninstall codex
$env:PYTHONPATH="$env:USERPROFILE\.knowitall2\app\src"; python -P -m knowitall2 app --remove-shortcut
```

The last command removes the app shortcut and its sign-in entry. To erase
your local memories too, sign out and back in (or restart) so the background
app has stopped, then delete `.knowitall2`.
