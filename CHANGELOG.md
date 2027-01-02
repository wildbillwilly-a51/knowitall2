# Changelog

## 0.40.1 (2027-01-02)

- **Give AI helpers more room to finish.** Quick learning and catalog filing
  now have separate output limits. The filing helper handles up to eight
  memories at once. Incomplete answers report when the output limit was reached.
- **Keep evidence with the right memory.** Tidy-up checks the scope of
  statements and their citations more closely. Inventory and project
  summaries use stricter checks for hostnames and addresses.

## 0.40.0 (2027-01-01)

- **Choose AI helpers on each computer.** In Learning, switch helpers on
  or off and choose separate models and reasoning levels for quick learning
  and catalog filing. The original agent still reviews each chat while
  helpers are active. Headless clients can use the helpers command.
- **Set a monthly limit.** Existing API allowances now renew on the first
  of each month at midnight UTC. Complimentary calls appear separately.
  The local meter counts billed and unknown usage and outstanding reservations.
- **Let shared tidy-up follow your recent chats.** With normal routing, the
  most recently used available agent handles shared upkeep. After 90 quiet
  minutes, the main engine takes over again. See the next choice in Learning.

## 0.39.2 (2026-12-31)

- **Keep completed learning results when a token count is missing.** Text
  about token usage in a conversation could interrupt learning after the
  agent had already answered. KnowItAll2 now ignores malformed counts and
  keeps processing the answer.

## 0.39.1 (2026-12-31)

- **Keep the conditions on standing rules.** Learning checks your original
  instruction, including project limits and exceptions, through final review.
- **Find the current setting.** Clear, dated corrections can replace an
  earlier value while preserving other details and the original history.
  Briefings and searches flag unresolved conflicts.
- **Read more reliable catalog headlines.** When a short description would
  change a limit, prohibition or exception, the catalog can show the original
  wording or direct you to the full memory.

## 0.39.0 (2026-12-31)

- **Keep explicit standing rules through final review.** When a model wraps
  your instruction in quotes, KnowItAll2 checks the original wording. The
  final reviewer can correct a preference to a rule when your words support it.
- **Choose who handles quick learning and catalog filing.** Both steps
  default to your agent. Each can use an OpenAI API model with a shared
  allowance on this computer. Final review stays with the original agent.

## 0.38.0 (2026-12-31)

- **Choose which programs can find a memory.** Under Other programs, you
  can share a memory with specific connections or with all programs. New
  lessons appear in shared search only for the program that added them.
  Private lessons stay out of shared search. Existing shares still include
  future connections, so review them before adding a new reader. Agents
  and programs with Search everything keep their existing access.
- **Connect an AI application.** The new [integration guide](docs/program-integration.md)
  includes runnable examples for permissions, retries and restricted requests.

## 0.37.1 (2026-12-30)

- **Faster searches in large memory stores.** Searches with several keywords
  could time out when looking across projects. The fix also speeds up finding
  related memories and checking for repeats. No setup changes or database
  rebuild are needed.

## 0.37.0 (2026-12-29)

- **Run Codex CLI and Claude Code together in a headless Docker container.**
  Each agent connects separately to the same server. Both use a persistent
  local copy that keeps working offline and syncs when the server returns.
  The container includes health checks. Background learning stays off until
  you enable it. Existing desktop installations need no setup changes.

## 0.36.0 (2026-12-28)

- **The Learning page shows KnowItAll2's share of your Claude use:** of all the
  Claude work on this computer in the last 7 days, how much was KnowItAll2
  learning from your chats, and how much the 7 days before. It is an estimate
  from list prices. Codex, other computers and the notes your agents read are
  not in it. It is worked out in the background; the first time takes a minute
  or so. Only the usage numbers in the chat logs are used.

## 0.35.0 (2026-12-27)

- **Other programs can use the memory on a server, and only as far as you
  tick.** A program that is not a coding agent, such as a console for
  repairing computers, gets a key of its own under **Other programs** on the
  server's page. It can search the memories you shared, add the lessons it
  learned, or, if you tick that too, search everything. It never gets a copy
  of the memory and cannot change what is there. A code that works once
  connects it, and **Remove** ends its access at once. This is for servers;
  nothing changes on a computer without one.
- A lesson a program marks as private is saved for your agents and not shared
  with other programs.
- After a backup is put back, every program is without rights until you have
  looked at the list again.

## 0.34.0 (2026-12-26)

- **Agents can correct a wrong memory the first time.** `correct` changes whole
  sentences now, not only a few words, and leaves the rest of the memory as it
  is. A correction is no longer refused because a sentence it adds has a "not"
  of its own, or because what is wrong stands in several places. Corrections
  that lose or turn around something the agent did not name as wrong are
  refused as before. On the real tries of three weeks 85 instead of 131 of 270
  are refused, and none that would have made a memory poorer gets in.

## 0.33.0 (2026-12-26)

- **A full search answer covers more of what was asked.** A search that names
  several things could be filled with notes about just one of them. When all
  its places are taken, an answer now adds up to two more notes for the words
  the others hardly cover. The notes shown before stay, in the same order. In
  a blind test on 200 real searches the answer was better for 24, worse for
  none and unchanged in value for the rest, and 9% longer on average.
- KnowItAll2 now records, by id only, which known notes learning was shown and
  which corrections it refused. This shows where repeated notes come from. It
  is kept on your computer and changes nothing that is learned or shown.

## 0.32.2 (2026-12-26)

- **Learning no longer takes another chat's message for your words.** What
  another Claude chat or a program sends stands in your place in a chat's
  log. Learning read it as if you had typed it, so a sentence such as "from
  now on, always ..." in it could be saved as your own rule. It is now read
  as a request from another agent, as Codex's already was. Conversation
  history marks a few more kinds of such messages, too.
- **`update.py --help` describes the update instead of running it.** The
  update script left out whatever was written after its name, so asking it for
  help started the update. An option it does not know now stops it.
- A sentence with two commands in it no longer looks like it holds a
  password. With a web address piped into the first command and
  `--password-stdin` only in the second, the address was taken for one.
- The server no longer cuts off connections when many arrive at the same
  moment. Only five could wait to be let in; now 128 can.
- The public tests run in four parts on Windows and on Linux. The Windows run
  had passed its limit of 25 minutes and was stopped before its end.

## 0.32.1 (2026-12-25)

- **Learning sees more of long commands and error messages.** It used to
  read only the first 800 characters of a command, and could miss an error in
  the middle of a long output. It now reads up to 3,000 characters of a
  command, its start and end when it is longer, and the first error message
  in what is left out. More of what worked is remembered. Learning from chats
  with long commands uses more tokens for it, about 15 to 30% in our tests.

## 0.32.0 (2026-12-25)

- **You choose where a server's updates come from.** On the server's
  dashboard, **This server** now has an address: an update server, with a key
  if it asks for one, or a public GitHub repository that offers server
  releases. It can be changed at any time. A release is installed only when it
  is signed with a KnowItAll2 release key, wherever it came from, and a key is
  never sent to GitHub.
- **One standard way to set up a server.** `deploy/install_server.py`
  downloads the newest signed release from the address you name and starts it
  with its updater, so a new server has **Update this server** from the start.
  A server built with `deploy/compose.yaml` moves over with its data; building
  it yourself still works. See `docs/server.md`.

## 0.31.0 (2026-12-25)

- **A chat is learned by the agent that did the work, and no other agent
  takes over by itself.** When Claude Code or Codex ran out of usage, the
  other one learned its chats without being asked, which used up an
  allowance you may have wanted to keep and sent the chat's text to the
  other company. Now those chats wait, with their place kept, until their
  own agent is back. The daily tidy-up waits for the main engine in the same
  way. Only when an agent's program is not installed on the computer does the
  other one learn its chats, since they would wait forever.
- **The other agent asks whether to catch up meanwhile.** When one agent is
  out for an hour or more and its chats wait, the other one asks you, in at
  most two chats and hours apart, whether to learn them until the first is
  back. A yes ends by itself with the first call that works again. You can
  also choose under Learning in the app, or with
  `knowitall2 learn --waiting-chats catch-up` (or `wait`).
- A chat that waits for its agent is no longer reported as waiting for the
  daily limit, and is not read again on every run while it waits. It is
  never set aside for its age, "don't record this chat" still works
  meanwhile, and waiting raises no "falling behind" warning.
- `learn --repair-history` uses the engine of the agent that did the work.
- When the main engine stays out for days, or longer than a weekly limit, a
  chat notice and `knowitall2 doctor` say that the tidy-up waits for it.
- **Your choices hold while a settings file is being saved.** On Windows a
  file that is being replaced is missing for a moment, and longer when the
  disk is busy. Whatever read it then went on as if nothing had
  been set: learning off, conversation history off, or automatic updates on
  although you chose "Ask me first". KnowItAll2 now waits for the save to
  finish and looks again. A file that really does not exist is still
  answered at once.
- **A choice is no longer lost when settings cannot be read.** Saving one
  choice at such a moment could write the defaults over the others:
  learning, conversation history and knowledge files share one settings
  file. The same went for learning's progress and the list of linked
  sources. Now nothing is changed and the command or the app says so. Two
  choices saved at the same moment on Windows are both kept.
- **Setup and updates keep Claude Code's and Codex's own settings.** Those
  programs replace their settings files too, and at that moment the file
  could look missing to KnowItAll2, which then could have left only its own
  entry in it. A file that looks missing is now only made when it stays
  missing, never put over one that comes back. The same goes for your
  CLAUDE.md and AGENTS.md.
- **Several programs can start a new store at once.** When many of them made
  the same new store at the same moment, one could rarely stop with "database
  schema has changed". It now starts over by itself.

## 0.30.2 (2026-12-25)

- **Passwords are recognized in two more forms.** KnowItAll2 never saves a
  password, and now also hides one that is piped into a command which reads
  it from its input (`echo ... | docker login --password-stdin`, `sudo -S`,
  `passwd` and others), and one kept in a variable whose name does not say so
  (`$p='...'`), when the same text uses the variable as a password or the
  value is clearly password-shaped. Ordinary commands, variables and
  placeholders stay readable. Not recognized: a value that looks like a
  plain name in a variable that nothing nearby uses as a password.

## 0.30.1 (2026-12-25)

Only the server changes; computers work as before.

- **Update the server from its own dashboard.** On a server that has an
  updater beside it, the dashboard's home page shows "This server": its
  version, whether a newer one is out and what is new in it, "Update this
  server", and "Go back" to the version before. The updater checks the
  release's signature and backs up the data first, and puts the old version
  back when the new one does not start. The server itself still has no access
  to Docker. A server without an updater shows nothing new and is updated by
  hand as before (see `docs/server.md`).
- **The server's data says which layout it is in** (`data-layout.json`), so
  that going back to an earlier version only brings back earlier data when it
  has to.

## 0.30.0 (2026-12-25)

- **An agent can take over what another chat left unfinished.** Say "pick up
  what Codex was doing on the export", or "my last chat ran out of usage, go
  on with it". The agent finds that chat among the project's Claude Code and
  Codex chats on this computer, reads what was said and done there, and says
  in a few lines what it understood, so you need not explain it again.
  Nothing is saved ahead of time and ordinary chats do not change. What a
  command shows from that chat's log is not learned a second time.
  The log is read as it is, so a Claude Code chat picked up in Codex is sent
  to OpenAI, and the other way round to Anthropic.
  `knowitall2 pickup` does the same on the command line.

## 0.29.0 (2026-12-24)

The computers and the server both change. Computers update themselves from
this version on; this one is put in by hand (or by the agent) as before.

- **New versions put themselves in.** Every six hours a computer looks for a
  new version in the release repository it came from, without changing
  anything. When one is there, it is put in in the background by the usual
  update (forward only, back to the old version if the new one does not
  start), with "What's new" in the app. It waits while learning runs, and
  for up to a day while Codex is open, whose settings can only change while
  it is closed. A version that could not be put in is tried again the next
  day. Only the installed copy updates itself, never a developer's checkout.
  In the app, Home shows the version and whether it is up to date; "Ask me
  first" turns automatic updates off, and then "Update now" puts a new
  version in.
- **Update every computer from the server's dashboard.** Each computer's
  card says whether it is up to date or behind, and "Update all computers"
  (or "Update this computer") asks them to update at their next report,
  when they next check in. Each computer checks its own release repository
  and follows its update setting. Computers set to "Ask me first" wait for
  someone to choose "Update now" on that computer. Older computers need
  their first update installed by hand.
- **An update that is cut short is repaired or finished by the next
  one.** When a file is in use while the files are replaced, the old
  version is put back at once. When the computer is turned off halfway,
  the next check, within about an hour, finishes the work. Before, every
  later update refused until someone ran a command. (A computer whose
  KnowItAll2 no longer starts still needs that command.) A download that stalls is now stopped, with everything
  it started, so it no longer holds up learning.

## 0.28.1 (2026-12-24)

- **No false alarm once conversation history is on.** The health check said
  that KnowItAll2's server did not start and should be reinstalled, because
  history gives agents one more tool than the check expected. Nothing was
  wrong with the server.

## 0.28.0 (2026-12-24)

- **KnowItAll2 can keep a history of your conversations, if you turn it
  on.** It is off until you do, in the app under Learning or with
  `knowitall2 conversations on`, and both first say what is kept, where,
  for how long and who can read it. It keeps what you and your agents say
  in Claude Code and Codex, with known kinds of passwords removed, in one
  file on this computer that is never sent to the server. Agents can then
  look up what was said before, and see which passage a memory came from.
  Older chats are added only if you choose that too.
- **A chat can be deleted from it in two ways:** the conversation alone,
  or also the memories that came only from it. The second empties those
  memories on the server and your other computers as each one syncs. You
  see what would go before it does.
- **"Don't record this chat" is now also followed by learning**, whether
  or not the history is on: nothing more is learned from that chat, and
  what was learned from it on its own is taken back. If KnowItAll2 misread
  you, `knowitall2 conversations include <session>` undoes it; the activity
  list shows that command when a chat is left out.
- **What you type while Claude Code is still working is read too.** It
  logs those messages apart from the others, so learning missed them,
  including a "don't record this chat" sent that way.
- **A search with many words gets a fuller answer.** Agents often ask for
  several things in one search. Few memories hold half of all those
  words, so the answer had empty places, and the memory with the missing
  step was left out or cut to one line. Those places are now filled, up
  to the number of results asked for, with whole memories that share at
  least two of the words, under their own heading below the answer.
  Nothing that was shown before is dropped, and a search that finds no
  match still says so. On 200 real searches, reviewers who did not know
  which answer was which found the new one better 52 times, worse never
  and no different 148 times. Answers are about 24% longer.

## 0.27.0 (2026-12-23)

- **An agent's search shows at least 8 results.** Codex usually asked for
  about 5, although 8 is the default. On 73 of its real searches, two
  reviewers who did not know which answer was which found the answer with
  8 results better 14 times, worse once and no different 58 times. The
  answers are about 29% longer. A larger number still works, and
  `knowitall2 recall --limit` on the command line shows the exact number
  asked for. Tested on Codex's searches; it applies to every agent.
- **The app has a "Did it help?" page.** How often KnowItAll2 is used
  does not say whether it helps, so the page shows what reading a sample
  of real chats found, for each agent and with the sample's dates and
  size: how often the agent got the right information, used it, and had
  it in time; how often it was in memory and missed; questions you should
  not have had to answer; and wrong or out-of-date advice. It says what
  such numbers cannot show. It also shows how long searches and briefings
  took in the last 7 days.
- **The first search after KnowItAll2 starts waits less.** Working out
  which records of linked sources are one machine read the same names and
  addresses again for every machine; each is now read once.
- `knowitall2 did-it-help add FILE` keeps a sample's results, which the
  page then shows; `knowitall2 did-it-help` prints them.

## 0.26.2 (2026-12-23)

- **Starting a chat and sending a message wait less.** On a store of
  23,300 memories a session's briefing took about 4.5 seconds and now
  takes about 0.6, and what KnowItAll2 adds to each message about half
  as long as before. Two questions it asks each time (which chats said a
  preference or taught a tool rule, and which memories came from this
  chat) read every memory of their kind; they now follow an index. What
  is shown is the same.
- `knowitall2 stats` tells how long searches and briefings took in the
  last 7 days. Each search's entry in the activity record also keeps
  what it was asked for (its scope and limit).

## 0.26.1 (2026-12-23)

- **Agents are no longer shown the same optional request over and
  over.** A request ("KnowItAll2 asks") rests four hours after a chat
  was shown it, on all your computers once they sync. A search carries
  one only when it is about something the search found. A check that
  fits any chat (are these two records one machine, does this software
  run there) is shown in at most 25 briefings; after that it waits for
  a chat that finds its machine. Before, five such checks were shown
  539 times in six days.
- When several chats start or search at once, one of them is shown a
  request, not all. A request that could not be counted as shown, such
  as while the memory store is busy, is not shown.
- An agent's answer to a request is no longer lost when another
  computer showed the same request before hearing of the answer, and a
  request that ended is not opened again. This is decided on the
  server, so update it first.
- A check that was shown its 25 times no longer keeps new ones from
  being asked.

## 0.26.0 (2026-12-22)

- **A machine can be noted as normally off.** A spare VM or a lab box
  powered on only for tests is off on purpose; a live answer could not
  tell that from an outage. A note now says so, with who gave it, when
  and why, and live answers and recall show it beside what the system
  reported. It changes nothing in the answer: every outage is listed
  and counted as reported, and the answer adds only how many of those
  minutes fell while a note was in effect. A note holds from when it is
  recorded until it is withdrawn, never for the time before, and
  nothing is deleted.
- Agents add a note with the `sources` tool's `expect` (or `knowitall2
  source expect`), giving a reason and their evidence: where you said
  or wrote down what the machine is for, never a power reading or a
  pattern of outages. Any agent can withdraw an agent's note
  (`unexpect`). You can add one on the server's page ("Machines noted
  as normally off"), and withdraw any; a note you entered is withdrawn
  only by you.
- A note is about one record of one linked system as it is now: a
  replaced machine under the same name starts without it. It is shown
  for another system's record only when that record was proven the same
  machine when the note was made and still is, never through a name.

## 0.25.0 (2026-12-22)

- **A machine confirmed in one linked system is read live in another.**
  When a known system was confirmed as one source's record (a VM in
  vCenter), a live read of another source (its outages in LibreNMS)
  answers for it too, if that source's record is proven the same machine
  by evidence both records report themselves: a serial, an SMBIOS UUID,
  or a MAC carrying the same address in both, from both sources' latest
  polls. A name match is never enough, nor is a third system's sighting
  (an address can pass to another machine between two checks), and
  anything said against the match stops it, as does the proof changing
  while a read waits. The answer says how the machine is known.
- **Recall points to live questions.** When a search shows what a
  linked system reports about a machine, it adds one line per machine
  naming the live questions that work for it now and how to ask them, so
  an agent asks for what changes (outages, power, state) instead of
  reading a stored value as current. A connected computer asks the
  server at most every five minutes, with a short wait, and leaves the
  line out when it cannot.

## 0.24.0 (2026-12-21)

- **Agents add their own live questions.** The `sources` tool's
  `define` adds a question to a linked system (any web API link, or
  LibreNMS): one GET of a path holding the record's own key, with the
  fields to show, each typed. No approval: any connected agent may add,
  change or remove one (naming its revision) with `undefine` or
  `knowitall2 source lookup`, and the server's page lists each with
  who added it, where the owner can turn it off or remove it. Questions
  live beside a link's plan, not in it, so adding one never undoes the
  review of what the link's records prove.
- An answer is checked field by field before it is shown: a required
  field missing or of another type, a condition unmet, a list whose
  count disagrees with what it holds, or a 404 for the record fails the
  read; nothing malformed is shown as "none". A question reads only its
  own kind of record (a VM question, a VM), takes no time window (only
  outages does), and is listed as working only when a read would run.
- vCenter: before a question is asked, the session must be the account
  whose rights were checked; the reader then waits while the server
  checks everything once more, so a question changed, removed or turned
  off meanwhile is never sent. KnowItAll2 now asks vCenter to close each
  session it opened (polls too). Examples in `docs/recipes/vcenter-questions.json` (a VM's power
  and size, a host's maintenance mode and boot time) and
  `docs/recipes/librenms-questions.json` (a device's availability).
- An owner's "allow anyway" for an added question holds only for the
  revision it was given to, so a question changed and changed back is
  not allowed again by itself.

## 0.23.2 (2026-12-20)

- **Live reads use what KnowItAll2 knows to find the device meant.**
  When a name is not certain, the devices suggested now include one
  whose memories often use the question's words, such as "synology" or
  "the nas" for a NAS the monitoring system calls only by its model
  ("56 of KnowItAll2's memories about this device mention 'synology'").
  These come last, after a checked placement or a matching name, and
  are never read until asked for by the device's own name.
- What can be asked live says `owner_exception` (an owner's allowance
  on an account not known to be read-only) instead of `allowed`, which
  read as if a read-only account's questions were blocked.
- **The `sources` tool says what `name` is for, for each action.** In
  0.23.1 the description of `name` for `read` replaced the one for
  `add`; a test now refuses any repeated key in the tool definitions.

## 0.23.1 (2026-12-20)

- **A live read takes whatever name an agent has.** The `sources` tool's
  `read` takes `name`: the linked system's own name for a device is read
  at once; anything else (your name for a machine, software that runs on
  one, a phrase, a misspelling) reads nothing, and the answer lists the
  exact device names it may mean and why (for example, "Vaultwarden runs
  on Saltbox host (checked)" or "named like 'frigat'"), so the agent asks
  again once instead of searching or asking you. Nothing is read on a
  guess: a device is read only by its own name, or for a machine
  confirmed as it.
- Outages are flagged as possibly a replaced device's only when the
  device really was replaced; every answer had said so for outages from
  before KnowItAll2 started tracking the device.

## 0.23.0 (2026-12-19)

- **Agents can ask LibreNMS when a device was down, live.** The
  `sources` tool's `read` action (and `knowitall2 source read`) asks
  the KnowItAll2 server, which reads LibreNMS's outages for one device
  in a window (the last N days, or this week in the asker's own time
  zone) and answers with each outage, whether it is still down and the
  time down in the window. Nothing read is kept. It runs only on the
  server, with the asking agent's own key, only on a link whose account
  is read-only (or a lookup the owner allows), and only for a device
  named as LibreNMS names it, or a known system whose LibreNMS record
  was confirmed as it: a name match is never enough. `lookups` lists
  what can be asked.
- The server page shows, for each linked system, what agents can ask it
  live (with Turn off, and Allow anyway where its account is not
  read-only) and its live reads (who, when, how it ended; never what was
  asked or answered).
- Polls and live reads of one link take turns, and credential reads
  take turns across every process on the server.

## 0.22.1 (2026-12-17)

- **vCenter's account check works on a real vCenter.** It no longer stops
  at vCenter's built-in NoAccess role, which vCenter lists without
  privileges (an empty list is left out). A
  role without its list is accepted only as that role, or when the
  account holds it nowhere; a held role whose privileges are not given
  still leaves the rights unknown.

## 0.22.0 (2026-12-17)

- **What a linked system's account may do is known before live reads.**
  Each link now records whether its account is read-only, can change
  things, or is not known, bound to the link's address, sign-in and
  credential. vCenter says so itself: KnowItAll2 reads the account's
  effective role on the root folder and on every VM, host, datastore and
  network it polls (GET only), daily and whenever the link changes. For a
  system that cannot say (LibreNMS), an agent checks the account on the
  system itself and records what it saw (`knowitall2 source rights`, or
  the `sources` tool's `rights` action). Live reads (next) will work only
  on a read-only account.
- Each link keeps its recent changes and who made them (`--by` names an
  agent on the command line). The server's page shows a "Linked systems"
  card: each link, its last poll, its account's rights and recent changes.
- Recipes may no longer ask a system to look again (`discover`,
  `rediscover`, `rescan`): LibreNMS's GET `.../discover` schedules a
  rediscovery.
- The one resend after updating from a version that kept no sync history
  no longer reads as if the server's memory had gone back. It is a check,
  not a recovery: the sync says so and that nothing was lost. A server
  that really went back (a backup put back, a new volume) is still called
  that.

## 0.21.0 (2026-12-16)

- **Machines and the software on them stay apart when memories are filed
  (the catalog guard).** The model only proposes where a memory belongs; code
  now checks it as it is stored. A virtual machine is never filed as the
  software it runs (or the other way round), a name two systems share decides
  nothing, and a machine named by its host name is filed under the machine
  linked sources already tie it to, at the same site only. Software is no
  longer given a machine's name or address as another name; those it already
  has stay as words to search by and never decide where anything is filed.
  A machine can no longer be confirmed as software.
- **Agents check what software runs on.** A software or service record whose
  "Runs on" note names a machine, backed by a memory that names it too,
  becomes an optional look-only request to the next agent that can check
  (two at a time; never the owner's). The answer is recorded, every computer
  shows it as "Runs on (checked)" and on the machine as "Runs here
  (checked)", and a note an agent found wrong is marked as such. A machine
  replaced under the same name does not inherit what was checked about the
  old one. `knowitall2 source runs-on` and `not-runs-on` correct one.
- When learning calls a new memory a repeat of an older one, the reasons for
  keeping or folding it are now recorded for analysis. Nothing kept changes,
  and these records stay out of the app's activity lists.

## 0.20.1 (2026-12-16)

- **ESXi hosts are known by their serials, so a hypervisor joins its monitor's
  record on proof.** vCenter's REST API gives hosts only a name and state; from
  vCenter 8.0 Update 3 the session KnowItAll2 already opens also reads a host's
  summary by GET, and the vCenter recipe now reads each host's service tag,
  UUID, vendor, model, ESXi version, cores, memory and boot day. On one
  install, both hypervisors (one of which reports the other's name) join their
  LibreNMS records by serial instead of waiting for an agent to check them.
- **A management interface no longer hides its machine's serial.** A monitor
  that reports the same service tag on a server and on its iDRAC (or iLO, BMC)
  made the tag look like a clone, so it proved nothing. The tag now stays the
  server's identity; the interface only reports it and stays its own row. Two
  machines sharing a tag still prove nothing.
- The recipe guide explains how to take one entry of a list as an identifier
  (a single follow-up with `where`) and how to read vCenter properties its REST
  API leaves out.

## 0.20.0 (2026-12-16)

- **The Inventory shows each machine once, whichever sources report it, and
  nobody has to sort records by hand (source identity, phase 2).** On one
  install's live data, 70 LibreNMS and vCenter records become 47 machines instead of
  62: 8 are joined on proof (the same MAC carrying the same address in both
  sources), 15 are put on one row because their names fit only each other and
  nothing disagrees (marked "matched by name, not proven"), and 11 are attached
  to the systems agents already know. The list, search, each record and recall
  all read this one answer, so they never disagree, and a record's own address
  opens its machine's page. What stays unsure (there, two hypervisors one of which
  reports the other's name, and one VM known to the other source only by address)
  stays as separate rows, and agents are asked, a few at a time, to check: they
  answer with `settle` (same_machine or different_machines, and what they saw),
  and the answer is kept as an assertion every computer reads. Nothing waits on
  the owner; the record page has "Same machine", "Not the same" and "Not this
  machine" buttons for when the owner wants them, and `knowitall2 source same` and
  `source apart` do the same from a terminal. Product names in the catalog
  ("Synology", "Dell iDRAC") are no longer attached to whichever machine matches
  first. Up or down is shown with since when, and as Unknown once its source has
  not finished a poll for twice its interval.
- **Any source can help prove two records are one machine, from its recipe
  alone.** A recipe may declare `sightings` (MACs its system saw at addresses: a
  router's ARP table, DHCP leases, a wireless controller's clients) and a
  record's `form` (vm, host, appliance, network or management). A MAC one source
  holds, seen at the address another source's record holds, joins them even when
  their names differ. Tested with three made-up products the code has never
  seen. The values a source last read still count when a part cannot be read now
  (a VM that is off).

## 0.19.1 (2026-12-15)

- **What you say stays with the work it was about.** A preference said in one
  project's chat is now saved for that project, not for every project, by the
  learner and by agents alike, unless you plainly make it a rule. A preference
  said once is no longer a briefing key point; said in enough chats, it still
  leads the briefing as one of your preferences. Everything you said, except
  your rules, now ages like any other memory unless you say it again, since
  your decisions and methods change after discussion. Existing memories keep
  where they were saved.
- **A correction takes the wrong memory's place.** `remember` (and
  `knowitall2 remember --wrong`) takes `wrong`: the exact words of the replaced
  memory that are wrong, from a phrase up to all of it. Those may change, and
  everything outside them must stay. Before, a correction could change only one
  detail, so a memory built on a wrong premise could not be corrected; agents
  saved the correction beside it, and the wrong memory kept coming first (a
  real chat, 2026-12-15). The refusal now explains this and no longer
  points to `distinct=true`, and the replaced memory records what was wrong.

## 0.19.0 (2026-12-15)

- **Recall points to more when a search asks for several things.** Agents often
  search with a long list of keywords that covers several needs. Memories that
  hold the broad words filled the answer, and the memory with the specific step
  was not shown, although the answer had room left. Recall now adds up to three
  one-line leads below the answer: an ID and the start of the text of other
  memories that share at least two of the keywords. The answer above them is
  unchanged. Leads are added only below an answer that shows something; below an
  empty one they were mostly off the point. A provisional or disputed lead says
  so. Leads are not numbered, so the news added to the same reply still includes
  them. On 89 December searches, rebuilt with each call's own query, scope and
  limit, leads appeared under 47 answers. Reviewers, judging each lead against the
  agent's context, found that a lead pointed to something the agent needed in 23
  of them, and that none misled (judged without the limit of three; the three
  shown are the first three judged). About half the leads are off the point, so
  the heading says they are not checked to fit.
  (docs/research/2026-12-15-learning-identity)
- **Linked sources keep evidence of what each record is, and the server can
  poll them (source identity, phase 1; nothing changes on screen yet).**
  LibreNMS and vCenter records now keep typed identifiers: serial numbers,
  SMBIOS and instance UUIDs, network-card MAC addresses and which address
  each card carries, host names and where a VM runs. Placeholders, error
  text, addresses read as serials, virtual and shared MACs, and any value two
  records of one source both hold are refused as evidence. A poll keeps each
  record's latest state and when each field last changed: an unchanged
  record is not written again, a status flip is not history, and a list
  (addresses, ports) changes only after two polls in a row agree. A part the
  source could not read keeps its old value and proves nothing. A machine
  replaced under the same name keeps its own record and history.
  `knowitall2 source shadow` prints, without changing anything, which records
  of two sources would be one machine and why, which are only suggested, and
  which conflict. Polling can move to the server: a computer connected to a
  server no longer polls, and `source export`/`import`, `scope`, `review`,
  `handover`, `enable` and `disable` move a link with the same id. The
  server polls in its own thread and refuses computers' writes to its
  evidence. (docs/source-identity-design.md)
- Database schema 5 adds the synced tables `source_links`,
  `source_bindings`, `identifiers`, `relations`, `assertions` and
  `memory_links`. Computers on 0.18 keep working beside 0.19 and ignore
  them; going back to 0.18 needs the backup taken before the update.

## 0.18.1 (2026-12-15)

- **A LibreNMS answer that cannot be trusted no longer empties the
  Inventory.** A device list that is missing, says something other than
  "ok", disagrees with its own count, holds an entry that is not a device, or
  names a device without an id or twice now fails the poll, so nothing
  changes and the link shows the error. Before, such an answer could mark
  every LibreNMS device gone.
- **A missing status is unknown, not Up.** A device whose status LibreNMS
  does not give, or gives in a form KnowItAll2 does not recognise, is shown
  as Unknown. The Inventory shows a status that is neither up nor down (such
  as Unknown or Suspended) as it is, in grey, instead of as Down, and shows
  vCenter's "Powered on" and "Connected" in green.

## 0.18.0 (2026-12-14)

- **A record for each project, in the Inventory.** Projects now have a page of
  facts like an asset's, under the Inventory's Projects tab: what it is for,
  status, users and current version; the repository, working folder, what it
  is built with, the database and tests; the web address, where it runs and how
  it is deployed; how people sign in and how agents get in. Tables list what is
  happening now, your decisions, the rules agents follow there, the systems it
  uses, how to do common things, and gotchas. Every value shows when it was true
  and the memories it came from, with the same checks as asset records (only
  cited facts, hosts and paths a cited memory names, URLs word for word).
  Practices stay in What it knows.
- **Filled with their own calls a day.** `project_calls_per_day` (3 by default)
  keeps the asset records' allowance whole. A busy project is refilled at most
  every three days. `knowitall2 catalog --projects` fills more on request. A
  record of the wrong kind (a project re-filed as software) is hidden and
  refilled.
- **Commands and URLs must be given exactly.** A command in a project record
  (how agents get in, a how-to step) must appear verbatim and complete in a
  memory it cites. A URL in any record, asset or project, must match a cited
  memory's whole URL, case and query included. Both are checked again each
  time a record is shown, so a value disappears from the page, the list and
  search once its memory is forgotten or replaced.

## 0.17.0 (2026-12-14)

- **An Inventory of your devices, servers, services and products.** A new
  Inventory page lists every asset in a sortable table (type, IP address, OS,
  where it runs, last update), with tabs by kind and a search that finds any
  name, address, OS, serial or installed program and shows which field matched.
- **A record for each asset, like an RMM's device view.** Panels for identity,
  network, system, hardware and product, and tables for installed software and
  ports, access methods (with Copy), recent changes and notes. Each value shows
  when it was true, the value it replaced, and the memories it came from.
- **Filled in as agents work.** The learner fills a few records a day
  (`inventory_calls_per_day`, 6 by default) and refreshes a record when its
  memories change. `knowitall2 catalog --inventory` fills more on request.
- **Linked sources: knowledge without a model.** Ask an agent to link any
  system with an HTTP API: a monitoring server, vCenter, a firewall manager, a
  configuration backup server, GitLab, NetBox. The agent looks at it, writes a
  recipe (data, not code) saying what to read and how it becomes records, tests
  it and links it; from then on KnowItAll2 polls it on its own (every 30
  minutes by default). Devices, servers, networks, projects and more appear in
  the Inventory with their site, fields, tables and what changed, and agents'
  searches mention them. Only GET requests are sent, configuration text is
  reduced to facts, and anything that looks like a secret is dropped; link with
  a read-only account. A poll that does not finish changes nothing. LibreNMS
  has a built-in plan. `knowitall2 source` manages links.
- **Credentials stay in your password manager.** Each link's read-only
  credential is typed once (`knowitall2 source credential <id>`, kept in a file
  only you can read), or read at every poll from any password manager or
  secret store whose command prints it (`--command bw get password <item id>`,
  `op read op://…`, `pass show …`, a PowerShell `Get-Secret`…), or from an
  environment variable (`--env`). Nothing is copied, so a rotated credential
  is picked up by the next poll. Only you set this, from a terminal; agents see
  where a credential comes from, never its value, and cannot change how a link
  with a credential signs in.
- **An example recipe for vCenter** (`docs/recipes/vcenter.json`): virtual
  machines with their guest name, address and OS, hosts with their VMs,
  datastores and networks. A follow-up request may now list the statuses that
  mean "nothing for this item" (`missing_ok: [404, 503]`), since vCenter
  answers 503 for a powered-off VM's guest. The linked-sources guide
  (`docs/sources-design.md`) is now part of the release.
- The memory database moves to schema 4 (new columns and a new synced table).
  Update the server before the computers. Computers still on 0.16 keep
  working with an updated server; once updated, a computer fetches everything
  from the server again once, so nothing its older version skipped is missed,
  and an Inventory record that is still empty on one copy never replaces a
  filled one on another. The copy kept before the upgrade is always of the
  older version, even when several programs open the database at once.
- The Inventory shows only what an active memory still supports, and an
  access command or web address only while a memory gives it word for word.

## 0.16.2 (2026-12-12)

- **Correct a specific phrase using direct evidence.** Look up the memory by
  ID, then use `correct` with the displayed version and the exact edits.
  Restoring or reconfirming a memory makes an older correction version stale.
- **Resolve a conflict without losing evidence.** A correction closes a
  conflict only when it produces the full accepted memory and the originals
  can safely share one successor. Otherwise, both memories remain active and
  the conflict stays open. Scoped edits use the approval flow for `correct`.

## 0.16.1 (2026-12-11)

- **Scan more servers at once.** Compact rows show the name, purpose, IP
  address, and platform. Roles and services are searchable and appear in
  tiles and system profiles.
- **Browse the library your way.** Switch between List and Tile throughout
  What it knows. Use Browse to jump between areas and Filter and sort to
  narrow results. Opening a source and returning restores your view.
- **Switch profile views faster.** Overview, Work log, and Sources reuse
  the loaded system data.

## 0.16.0 (2026-12-11)

This update covers the workstation and shared-server dashboards.

- **Find a server by what it does.** Search names, addresses, and hosted
  services in the server inventory. Filter entries and sort by name, IP
  address, or observation date.
- **See system details up front.** Open a server for its address, technical
  specs, roles, and hosted services. Copy an address when the evidence
  supports it, and inspect competing reports when sources disagree.
- **Browse work and sources separately.** Filter the dated work log or look
  through original memories from the Sources page.

## 0.15.0 (2026-12-11)

Update KnowItAll2 on your computer to use the new library in its local dashboard.

- **What it knows is now a knowledge library.** Browse systems by area, or
  open separate directories for projects and practices. Switch between
  lists and cards, sort entries, and filter by type or guide coverage.
- **Find the section that answers your question.** Search names and aliases,
  guide sections, or source memories across the library or within a category.
- **See where the information came from.** Guides use active learned memories.
  Open the original wording, see whether it has been verified, and follow
  relationships between systems and projects.

## 0.14.11 (2026-12-09)

Update KnowItAll2 on your computer to get this fix. No server update is
needed.

- **Setup covers both supported agents on a computer.** On a local profile,
  `knowitall2 setup all` registers Codex and Claude Code when detected and
  respects agents you chose to skip. Shared profiles still use a separate
  join code for each agent.
- **Setup status agrees across update, Doctor, and the app.** If an installed
  agent still needs setup, KnowItAll2 shows how to add or skip it. Updates
  can repair a partial registration (GitHub issue 3).

## 0.14.10 (2026-12-09)

Update the server to get this fix. Existing 0.14.x clients can use it.

- **An older project edit no longer blocks the whole upload.** When two
  computers send different versions of the same project or other shared
  metadata, the server keeps its newer version and continues processing
  the rest of the upload (GitHub issue 4).

## 0.14.9 (2026-12-07)

Only the computers change; the server can stay on 0.14.7.

- **Tidy-up falling behind is a status, not a problem.** It was written to
  the problem log every day, though it only means tidy-up's own daily calls
  ran out while its queue grew, and it catches up by itself. The Learning
  page now says so, with the remedy, and its Advanced settings can raise
  "Most tidy-up calls a day". It is not shown on Home. `doctor` gives the
  same advice.

## 0.14.8 (2026-12-07)

Only the computers change; the server can stay on 0.14.7.

- **Codex setup no longer breaks when Codex edits its settings.** KnowItAll2
  used to mark its entry in Codex's `config.toml` with BEGIN and END comment
  lines. When Codex deleted and re-added that entry, it dropped the BEGIN
  line, and setup and update then stopped with "damaged KnowItAll2 block"
  until the file was edited by hand (GitHub issue 2). KnowItAll2 now finds its
  entry by name and recognizes it by what it runs, so Codex can move or drop
  comments freely. Old BEGIN and END lines are removed at the next update
  while Codex is closed; every other line of the file stays as it was.
- **Safer Codex setup.** An entry named knowitall2 that runs another program
  is never changed or removed, connecting to a server spends its one-use join
  code only when setup can finish, and a damaged value in KnowItAll2's entry
  is rewritten instead of stopping the health check.

## 0.14.7 (2026-12-07)

The computers and the server both change. Update the server to see the
grouped hiccups on each computer's page; an older server shows each
computer's newest entry instead.

- **Problems no longer sound an alarm.** Home's Needs you used to count every
  problem recorded in the last week, though almost all were hiccups
  KnowItAll2 handles by itself, such as waiting out a usage limit. Needs you
  now lists only what is wrong right now and what to do about it.
- **Hiccups, explained.** Activity's Problems tab is now Hiccups. It shows the
  last 30 days, with repeats folded into one line per kind: what happened in
  plain words, what KnowItAll2 does about it, whether it is normal,
  unexpected or needs a person, how often, and whether it happened in the
  last day. The raw entries are under Technical details, and Clear the list
  hides what you have seen.

## 0.14.6 (2026-12-07)

The server changes; computers can stay on 0.14.5.

- **Follow one memory on every computer's page on the server.** A computer
  whose app is not running (asleep, off, or an older version) now shows the
  same Follow one memory card as its own app: a memory it learned from a
  chat, and the lookups on any computer that later returned it. The server
  builds it from the shared memory. A live computer shows its own app's card
  as before.

## 0.14.5 (2026-12-06)

Only the computers change; the server can stay on 0.14.4.

- **A computer updated before its server checks back within minutes.** A
  computer is usually updated a few minutes before the server. When its
  first report or live view reached the older server, it waited a day (the
  report) or an hour (the live view) before asking again. Now it asks again
  after 15 minutes (the report) and 5 minutes (the live view).
- **Clearer guides for testers.** The install, privacy, learning, server and
  restore guides describe what KnowItAll2 does today, including the
  `knowitall2-known/` files it writes into project folders and how to turn
  them off, custom agent and server setups, and how to report a security
  problem privately (`SECURITY.md`). Public releases are checked on Windows
  and Linux from the exact published files.

## 0.14.4 (2026-12-06)

The computers and the server both change. Update the server for the live
computer pages; a computer works with an older server as before.

- **The app's address works on its own.** http://127.0.0.1:4190/ opens the
  app in any browser on the computer, with nothing to open first and no
  sign-in. Setup and every update start the app in the background, so the
  address works at once, and it starts again whenever you sign in to the
  computer. Other web sites still cannot read or change anything in it.
- **Each computer on the server's dashboard is its own app, live.** Opening
  a computer on the dashboard shows that computer's app exactly as it looks
  there (Home, What it knows, Questions, Learning, Activity), with every
  number read from the computer at that moment. It only looks: a button that
  would change something says to use KnowItAll2 on that computer. A computer
  whose app is not running (asleep, off, or a computer without a desktop)
  shows what it last reported instead.

## 0.14.3 (2026-12-06)

The computers and the server both change. Update the server, then the
computers; a computer works with an older server as before.

- **Clients detect when the server is restored from a backup.** Before,
  a server restored together with its whole volume kept counting from
  where the backup left off, so a computer that had already seen later
  changes could miss new ones, and changes the server had accepted after
  the backup were gone from it. The server now marks every change with a
  random token, and each computer checks the newest one it saw at every
  sync. When the server's history no longer matches, the computer stops,
  fetches everything again and sends back what it has, each memory on the
  version it was built on when available, so the server can recover
  missing changes while keeping newer ones.
- After the update, each computer sends everything once at its first sync
  with the new server. This is expected.
- Computers on an older version keep syncing as before but are not
  protected until they are updated. See [Restoring a server backup](docs/server.md#putting-a-backup-back)
  for the requirements and limits.
- The secret filter no longer mistakes code that computes or looks up a
  value, such as `token = lower(hex(randomblob(16)))` or `token = row[1]`,
  for a written-down secret.

## 0.14.2 (2026-12-06)

Only the computers change; the server stays as it is.

- **The daily tidy-up no longer falls behind.** It had 1,747 memories
  waiting and the queue grew every day. About 1,180 were older memories
  whose label was lowered from "observed" to "unverified" on 2026-12-05:
  the record of a review covered the label too, so a label-only change put
  each one back in line, though what it says had already been checked. A
  change of label alone now keeps the review. The rest grew about 80 a day:
  when the learner keeps a near-repeat or a correction beside the memory it
  just compared it with (because folding it in would lose a detail), the
  tidy-up checked the pair again, and changed only 2.7% of them. Those now
  count as reviewed, and the next tidy-up gives the same credit, once, to
  the ones kept before. On a copy of the store, the waiting reviews went
  from 1,748 to 202, with no added model calls.

## 0.14.1 (2026-12-06)

The computers and the server both change, as in 0.14.0.

- **0.14.0 together with 0.13.5.** 0.14.0 was built alongside 0.13.5 and
  left out its two fixes (usage limits known by what they say, and an app
  left open through an update asking to be reopened). 0.14.1 has both, with
  everything in 0.14.0. Update to 0.14.1 rather than 0.14.0.

## 0.14.0 (2026-12-06)

The computers and the server both change. Update the server to see the
computers on its dashboard; a computer works with an older server as before.

- **The app is a web page you can bookmark.** It opens in a normal tab of
  your browser at http://127.0.0.1:4190/ instead of a window of its own, and
  keeps running when the tab closes, so the bookmark keeps working. It
  starts in the background when you sign in to the computer (Windows'
  Startup folder, or the desktop's autostart folder on Linux), and opening
  it from the Start menu opens another tab. The address is still reachable
  only from this computer: the page signs the browser in with a cookie the
  first time it is opened from the shortcut, and refuses requests from
  other sites. An update restarts a running app so the bookmark shows the
  new version.
- **The server has a dashboard.** The server's page, once you sign in, links
  to a dashboard at /dashboard/ that looks like the app. It lists every
  computer connected to the server, whether it is active, and what it is
  doing: learning now or idle, chats waiting, today's work, what needs you,
  and what it did lately. Each computer sends that report every few minutes
  while it syncs or its app runs. The dashboard also shows the shared
  memory (What it knows, each system and memory); it only reads, so changes
  are still made in a computer's app.

## 0.13.5 (2026-12-06)

Only the computers change; the server stays as it is.

- **A usage limit is known by what it says, not its name.** Claude's newer
  message, "You've hit your 5-hour limit · resets 3am", matched none of the
  names KnowItAll2 knew ("usage limit", "session limit", "weekly limit"), so
  each learning call was taken as a failed chat: Claude was never paused and
  its chats did not move to Codex, and the app counted a problem. Now a
  message that says a limit was hit or reached, or that a limit resets, is
  read as a usage limit for Claude and Codex alike: that engine waits until
  the reset and the other one takes its chats. A limit of the chat itself (a
  context or token limit) still counts against the chat, since waiting would
  not change it.
- **An app left open through an update asks to be reopened.** A window
  opened before an update judged the new agent settings with its old code
  and said both agents were "not fully connected". The app now notes the
  version set up when it started; when another is installed, it says
  "KnowItAll2 was updated to … while this window was open" with how to
  reopen it, and leaves the agents unchecked until then.

## 0.13.4 (2026-12-05)

Only the computers change; the server stays as it is.

- **The app shows both learning engines.** It said learning used "your
  Claude Code sign-in", though each chat is learned by its own agent's
  engine: Codex chats by Codex, Claude Code chats by Claude Code. Home now
  lists both, with what each one learns and how many chats it learned today,
  and the Learning page has a "Who does the learning" table: each engine's
  model, its chats and filing calls today and in the last 7 days (with any
  it took over while the other was paused), and whether it is ready, paused
  until a time, or not on this computer. The setting that picks one is now
  called "Main engine": it does the daily tidy-up, and with learning by
  source turned off it learns every chat.
- **Look-ups are called look-ups.** Home's last stage said "Agents get help"
  for every look-up that returned something, which says nothing about
  whether it was the right thing. It is now "Agents look it up", and the
  chart and the Activity filter say the same.

## 0.13.3 (2026-12-05)

Only the computers change; the server stays as it is.

- **The app stays quick while it counts chats waiting for learning.** The
  count reads every chat file, about 14 seconds of work, and ran inside the
  app, so every screen answered slowly meanwhile (Home's numbers took about
  4.5 seconds instead of 1). It now runs in a process of its own at a lower
  priority, and the screens answer as fast as when nothing is counted.

## 0.13.2 (2026-12-05)

Only the computers change; the server stays as it is.

- **The app wears the Home Remote's After Hours skin**: dark glass on deep
  indigo, a copper accent with black text on it, square 3 px corners,
  borderless controls with a soft gradient, the day's loop on a copper-lit
  panel with the remote's dotted texture, and a copper glow for what is on
  or just happened. It is one look in every system theme, as on the remote;
  text keeps at least 4.5:1 contrast.

## 0.13.1 (2026-12-05)

Only the computers change; the server stays as it is.

- **A search that names a system also shows how to reach it.** An agent that
  searched for a file server's name together with its guess at the method
  ("credentials", "SMB", "access") was shown memories about another way in,
  while the memories that said how to reach the server were ranked out, and
  it asked for credentials it did not need. Now a search that names a
  catalogued server, service, device or program, by its name or an alias,
  also lists up to six of the memories filed as how to reach it or where its
  sign-in is kept, below the results it showed before, which stay exactly as
  they were. Each added memory says which system it is for. A system gets
  them only until three are in view, and several systems named take turns.
  A nickname two systems share names neither of them, and where one name
  holds another ("Alpha Console" and "Alpha"), the longer one counts. They
  keep to the search's scope like everything else. On a copy of a store of
  18,000 memories, replaying 1,500 real searches, those naming a system with
  such memories showed one 550 times out of 554 (124 before); no search lost
  or reordered a result it showed; answers grew by about 15% on average.
  Limits: what the catalog filed as a general how-to, or under another
  system, is not added, and a memory in another project is not added to a
  search of this project.
- **A memory time stored without a time zone no longer breaks a search.** The
  store writes times in UTC; one that was not is now read as UTC when results
  are ranked, and one that cannot be read is ranked as recent, as before.

## 0.13.0 (2026-12-05)

The app, reviewed and redesigned as a dashboard you can use yourself and show
to someone else. Only the computers change; the server stays as it is.

- **Home replaces Overview.** It says in one sentence what KnowItAll2 is,
  then shows what needs you (or that nothing does, and what was checked);
  its work today in four stages, agents work, it learns, it remembers,
  agents get help, each lighting up as something happens there; a live feed
  in plain sentences; one real memory followed from the chat it was learned
  in to an agent that was given it, with a step that is not recorded shown
  as not recorded; the last two weeks; and the connections. "Connected" and
  "updated N seconds ago" are separate, so numbers that stopped coming in
  look old. The server's address is no longer on screen, and search words,
  memory text and error details stay behind "Details".
- **What it knows and Memories are one screen.** One box searches every
  memory and names the systems that match; the systems stay as cards, and
  every memory can be listed with the old filters.
- **Plain words everywhere.** Activity, Learning and a memory's history say
  what happened in sentences ("Codex looked something up in homelab and got
  3 matches") instead of internal summaries; Learning shows each review as
  a short line with what it kept and turned down folded under it, and each
  run opens to every idea it considered.
- **The slow screens are fast.** What it knows took 40 to 55 seconds on a
  database of 18,000 memories: it now reads every filed memory once instead
  of once per system, and keeps the result until a memory changes (about 3
  seconds the first time). Learning took about 105 seconds: the count of
  chats waiting is now made in the background, one at a time, shown with
  its age and kept between windows; and the learner itself compares chat
  files about 15 times faster, by remembering each path's identity (a dry
  run over 2,961 chats went from 4 minutes to 14 seconds), which also
  shortens every learning run. Where each question's memory came from is
  remembered too, so Home and Questions no longer re-read the journal for
  each question every few seconds.
- **Changing screens shows the new screen's frame at once**, with a loading
  state, starting at the top; an answer meant for a screen already left is
  dropped instead of replacing the one on view.
- **Accessibility.** Faint text and button colors meet 4.5:1 contrast in
  both themes; every disclosure and learning run opens with the keyboard;
  the connection status stays visible in a narrow window; times on the
  page update; a skip link leads to the page.

## 0.12.21 (2026-12-05)

This release changes both the server and the computers. Update the server
first: computers on earlier versions keep syncing with it, without the new
checks they do not send for.

- **A memory's "last confirmed" date is the date of what confirmed it.**
  Saying a memory again with weaker support, such as an agent repeating what
  a command once showed, marked it confirmed that day: old evidence looked
  new, and a status could stay in use past its time. Only support at least
  as strong as the memory's label now moves the date, and only to when that
  support was given: for the learner, the time of the chat it read, not when
  it read it. Weaker support, or support with no known time, changes
  nothing. A memory imported without dates has no confirmed date, and its
  age counts from when it was first saved. Recall shows when a memory was
  first saved and when it was last confirmed. The server keeps the latest
  confirmation whichever computer's version it keeps, and a status that ran
  out comes back only with support as strong and later. Limits: a computer
  on an earlier version still moves the date on a weaker repeat on that
  computer; the time of a chat is that of the user's message or the end of
  the part read; a check an agent reports when it settles a question counts
  as made then.
- **A memory is retired only once the memory that replaces it is on the
  server.** The server could take the retirement and refuse the
  replacement, leaving neither in use (both stayed in history). The
  retirement now waits until the replacement is taken, and is set aside
  with it when it is refused. The server also checks that the replacement
  is in use, in the right place, and still says what it said when the
  memory was retired; a replacement merged with the same words saved on
  another computer counts. No chain of replacements can lead back to the
  memory it starts from. Limits: from computers on earlier versions, the
  server checks only that last point; a change sent before this update
  counts as taken; only replacements and maintenance passes wait this way,
  not other changes saved together.
- **A maintenance pass counts as finished only when the server took its
  changes.** A background maintenance pass whose changes the server refused,
  or replaced with another computer's version, was still treated as done:
  its note of what it had reviewed went out and its turn ended as though
  its changes were in. The pass now keeps its turn until its own changes
  are settled, its notes wait for those changes and are set aside with them
  when they are refused, and a health notice says when some were refused or
  replaced. An earlier refusal unrelated to the pass does not hold it up.
  The catalog command run by hand works the same way. Limit: a pass's notes
  wait for all of its changes, not only the ones they are about.
- **A model call counts against the allowance even when it times out, on
  the day it started.** A call that timed out after it started was not
  counted, and a call was dated by when it finished, so the same call could
  count on a different day before and after it finished. A started call
  that times out now counts, every call is dated by when it started, and
  the weekly sample is marked used before its call, so an interrupted one
  is not taken again. Limits: a weekly sample refused before it starts is
  used up for that week; with several computers, the sample can be taken a
  second time after a computer was interrupted while holding it.

## 0.12.20 (2026-12-04)

- **"Observed" now needs a command that printed what the memory says.** The
  learner labels a memory "observed" (shown by a command's output, which gives
  it more weight than an agent's inference) only when one command it trusts
  had every address, path, host name, version and number it recognizes in the
  memory in what was typed or printed, and printed at least one of them other
  than a number. The memory must name the address, file or host it is about,
  and must not hold words such as "not", "no", "failed" or "missing". Before,
  a quote found in what such a command printed was enough, even when the
  output did not support the memory: the first line of a ping that got no
  reply made "the host is reachable" observed. A ping now counts only through
  its numbered echo-reply lines, not an error a router sent back. A file a command printed (cat, type, Get-Content and the
  like) no longer counts at all, wherever it was read: a transcript does not
  tell which host and file system read a path, and a review kept as a file
  had passed for a system's settings. Commands that report a system's state
  still count. The check compares words and numbers, not meaning, and it
  never labels a memory that the previous rule would not have. On the chats
  measured, the learner would label almost nothing "observed" this way; an
  agent still can when it checks something itself. Memories already labelled
  keep their label.

## 0.12.19 (2026-12-04)

- **A correction of one detail keeps more of the rest.** A correction made
  without you (an agent's `remember` with `replaces`, the final review of a
  chat, a settled conflict) may change one detail and must keep the other
  words. The words it could change freely were the search's list of common
  words, and some of those carry meaning: a corrected host or schedule could
  also turn "and" into "or", "from" into "to", or "if" into "unless". Those
  words now count like any other, and so do "when", "then", "can", "could",
  "should", "will", "would" and "any". An option of a command (`-R` is not
  `-r`) and a path that starts with `/`, `~/`, `./` or `../` keep their
  capitals in the comparison; in a path with a space, only the part before
  the space does. The check compares words, not meaning: articles and
  similar small words can still change, and what a correction adds is not
  checked except an added "not", so an added "only" can still narrow what it
  leaves in place. A correction that rewords more than it corrects is
  refused more often than before; say the whole memory again with only the
  wrong detail changed.
- **A tag set while lessons are sorted by command is kept.** Sorting lessons
  by the command they are about asks the model, which takes minutes. A tag
  set on a memory in that time, such as the mark that it is disputed, was
  taken off again when the answer came back. The answer is now applied to
  the memory as it is by then, and a memory that was retired or reworded in
  that time is left alone.
- **The ID of a corrected memory leads to its correction.** An older
  briefing or note may still hold the ID of a memory that was since
  replaced. Recall of that ID said only that nothing active was there; it
  now shows the active memory that stands in its place and says so, when
  both are within the scope searched. A replacement outside that scope is
  not shown or named; searching everywhere finds it.

## 0.12.18 (2026-12-03)

- **Learning starts on its own on Windows.** With learning on, setup and
  updates register one Windows task for your profile that checks at sign-in
  and every ten minutes whether learning should run. Before, learning started
  only when a chat began or from the app, so chats could wait hours after the
  budget had room again. The usual limits still apply: one run at a time, at
  least 30 minutes between automatic starts, and the daily allowance. Turning
  learning off, or removing KnowItAll2 from the last agent, removes the task.
  Doctor shows when it last checked. Other systems are unchanged.
- **Finished chats are reviewed sooner.** The daily allowance for reviewing
  finished chats is now 100 calls instead of 60; it was used up every day,
  leaving chats waiting about two days. It is a ceiling: calls are made only
  for chats that wait. An update moves an install still at 60 to 100 and
  leaves a limit you set in the app as it is.

## 0.12.17 (2026-12-03)

- **A status correction that removes "not yet" is one change.** "The fix is
  not deployed yet" can now be corrected to "The fix is deployed", and the
  same for "no longer", "not ... anymore" and "still not". Before, the time
  word counted as a second change and the correction was refused, so agents
  forgot the old memory and saved a new one, losing the link between them.
  A time word goes with its "not" only in its usual phrase and in the same
  clause; anywhere else ("the longer timeout", "Y still runs") it still
  counts as a detail the correction must keep.

## 0.12.16 (2026-12-03)

- **Corrections keep every claim, whoever makes them.** A correction made
  without your own words may add details, swap one word, or add or remove one
  "not", but it may not leave a claim out: "encrypts and compresses backups"
  can no longer become "encrypts backups". Keeping the older memory in a
  disagreement follows the same rule. When it refuses, both memories stay and
  the question asks for the whole corrected memory. Disagreements are now
  shown with both memories in full, on the command line and in chats.
- **Deleted review records stay deleted.** The server remembers each delete,
  so a computer sending from an older copy can no longer bring one back.
- **Maintenance holds its turn from start to finish.** It takes the turn
  before it syncs, checks the turn is still its own before each model call
  and each change, and lets it go only once its changes have reached the
  server; otherwise the turn runs out on its own. Only the computer that took
  a turn can renew or end it. A confirmation of a status always wins over its
  automatic expiry.
- **The review budget survives a crash.** Each background model call reserves
  its place in the budget before it starts, and if the budget cannot be read,
  nothing that spends it runs until it can. Filing during `learn --documents`
  counts as your own work.

## 0.12.15 (2026-12-02)

- **A correction keeps what it does not correct.** When an agent saves a
  memory that replaces another, it may change one detail and add more, but
  it may not leave out the older memory's other details. A replacement that
  would drop them is not saved; the agent is told what it left out and asked
  to give the whole memory with only what is wrong changed. Your own words
  still replace anything.
- **Conflicts no longer settle by dropping details.** When two memories
  disagree and the newer one leaves out what the older one says, neither an
  agent's check, the background review nor the week-old fallback replaces the
  older one any more. Both stay, and the question waits for a whole
  correction. Learning keeps both and asks, instead of replacing.

## 0.12.14 (2026-12-02)

- **Maintenance reviews each memory version exactly.** New and changed
  memories are reviewed first, several to a call and each beside its closest
  related memory, with a small weekly sample of older ones. Each version gets
  its own review receipt, so a reshuffle no longer makes everything due again.
  Status notes that will expire on their own are left to expire.
- **A memory counts as reviewed only when its review is settled.** If the
  reviewer reports a problem that cannot be applied as given, or names a
  record it was not shown, the memories involved are reviewed again instead
  of being marked done. A malformed answer is refused without stopping the run.
- **Maintenance leaves a correction that would drop details for a checked
  fix.** It replaces an older memory with a newer one on its own only when the
  newer one changes a single detail and keeps the rest word for word.
- **Your agents tell you when KnowItAll2 needs attention.** The next active
  Codex or Claude chat can pass on a warning when maintenance is blocked or
  falling behind, sync keeps failing, or a chat has waited 36 hours to be
  learned, with what it means and what can be checked. Each problem is told
  once, and its recovery is reported to the same chat only after a review has
  actually worked again.
- **The longest-waiting chats are learned first,** and a chat you reopen keeps
  its place. Small filing batches after work can wait up to 30 minutes to be
  sent together.
- **Recall points to related projects.** When a search matches a device or
  system that another project also knows, recall lists up to two pointers to
  check, and it shows when a memory has an open recheck.
- **`knowitall2 doctor` shows the maintenance queue:** what is ready, waiting,
  held by a question, and left to expire, with intake and calls. An optional
  catch-up allowance (`maintain --reserve`, off by default) can be enabled for
  one designated computer.
- **Shared memory keeps newer review receipts.** The server no longer accepts
  a delete from a computer that has not seen the latest version of a review
  record; it sends that version back instead. Maintenance also waits for a
  successful sync before it starts.

## 0.12.13 (2026-11-16)

- **Questions that no longer apply are closed.** When one of the memories a
  question is about has been retired or replaced, the question closes, at
  whatever point it had reached. Before, such questions could still be handed
  to you, and their memories stayed marked as disputed.
- **You are asked only about what you said.** A disagreement between two
  agents' findings about a system is no longer handed to you because no agent
  checked it: you usually cannot check a system either. If the evidence does
  not settle it, it stays open as "Not settled yet", with both memories kept and
  marked as disputed, and it is listed in the app with what is being looked
  into. Questions about your own rules, preferences, decisions, and statements
  still come to you.
- **No more coin tosses.** A week-old disagreement is settled automatically only
  by stronger evidence or the later of two observations: never between two
  guesses, nor after an agent looked and could not tell.
- **Unanswered questions stay open.** They used to close after 30 days as if
  answered, which also removed their warning.
- **Requests to agents take turns.** A check or a request now ends only with
  age, not with how many times a briefing or search showed it, and the
  relevant requests are shown in turn.

## 0.12.12 (2026-11-15)

- **Learning works with Claude Code, Codex, or both.** Each chat is learned
  by the app it came from: Claude Code chats by Claude (Sonnet), and Codex
  chats by Codex (gpt-6.1-sol at medium effort). If one app is not installed,
  is signed out, or has reached its usage limit, the other takes over.
  A computer with only one of them learns everything with that one. To learn
  every chat with one app instead, use `learn --route-by-source off`.
- **Every model call is accounted for.** KnowItAll2 now keeps one record of
  each model call it makes: what it was for, which chat it read, whether the
  engine actually ran, and what came of the answer. `knowitall2 stats` shows
  the last seven days of calls by purpose. Calls that never reached a model
  (a paused engine, a memory waiting for source review) are no longer counted
  as calls.
- **A catch-up no longer stops the next day's learning.** Calls made by
  `learn --ignore-daily-limit` are counted on their own, so they no longer use
  up the daily allowance that background learning needs.
- **The catalog's work is measured.** Each catalog call records how much it
  filed or described and how long memories waited to be filed.

## 0.12.11 (2026-11-13)

- **Repeated indecision is recognized even when it varies.** The final review
  of a chat sometimes leaves different memories undecided each time. After it
  has done so twice, the next review sets aside whatever it leaves undecided
  and learns the rest of the chat.

## 0.12.10 (2026-11-13)

- **Codex chats are learned after Codex compresses or archives them.** Codex
  compresses a chat's file about a week after it goes quiet, and moves chats
  you archive to another folder; KnowItAll2 used to lose track of them, so a
  chat not yet learned by then was never learned. It now follows each chat
  wherever Codex keeps it and resumes where learning left off. Reading
  compressed chats needs a zstd decoder: Python 3.14 or later, the zstandard
  package, the zstd program, or Node.js 22.15 or later. Without one the health
  check says so and the chats wait, with nothing lost.
- **Old history stays history.** Chats that were already old when KnowItAll2
  first saw them are set aside quietly; only chats it knew and did not learn
  in time are reported as missed.

## 0.12.9 (2026-11-13)

- **One undecided memory no longer blocks a whole chat.** When the final
  review keeps leaving the same few memories undecided, it now sets those aside
  for later review and learns the rest of the chat, instead of retrying the
  whole chat indefinitely.

## 0.12.8 (2026-11-13)

- **Your own chats are learned first.** Headless Claude Code runs that other
  tools start (`claude -p` and the Agent SDK) are no longer learned as if they
  were your chats, matching how Codex `exec` runs were already treated. On a
  busy workstation they had taken most of the daily learning budget, so real
  Codex chats waited days and later chats asked again for what those had
  settled.
- **Codex chats opened from ChatGPT are learned.** A Codex desktop chat started
  through Work Partners gets its task from another agent, not as a typed
  message. It is now learned, with that task marked as not the user's own words.
- **Chats that waited go first.** Background learning still takes the newest
  chats first, except that one waiting two days or more goes ahead of them,
  longest-waiting first, so newer work can no longer hold it back until it
  is set aside.
- **The health check says when learning falls behind.** A new "learning
  backlog" line counts your chats still waiting to be learned, including
  queued recoveries and chats set aside unlearned, and needs attention once
  one has waited more than two days.

## 0.12.7 (2026-11-09)

- **Checkpoint conflicts hold only the affected transcript.** Other chats can
  keep learning, and the health check reports recorded conflicts that need
  attention.
- **Repair follows the physical transcript.** When an original and a resumed
  file share a session ID, an explicit repair verifies the source of each
  pending record and keeps sibling checkpoints separate. It preserves original
  checkpoint evidence and can resume after an interruption. Repairs remain
  opt-in. See the testing guide for the recovery commands.
- **Agents check what is already known.** Updated instructions tell agents to
  recall project details before asking users to repeat them and to check for
  an existing deployment before proposing another one.

## 0.12.6 (2026-11-05)

- **Health checks accept equivalent default data homes.** Explicit and implicit
  defaults match. Custom locations, Python/options changes and modified hook
  code still fail validation; working registrations no longer require remembering
  an environment-variable workaround.
- **Automatic memory excerpts remain experimental and off by default.** They await
  decision-level usefulness validation. Opt-in test coverage includes explicitly
  named/active related projects and eligibility filtering before candidate limits.
  Source data must be checked before the limit in historical evaluations too.
- **Memory references resolve directly, and unshown news stays pending.** Recall
  resolves IDs supplied in briefings and references while retaining
  scope and active-record checks. Message and tool news leave unshown memories
  pending rather than marking an entire capped batch as seen.

## 0.12.5 (2026-11-02)

- **One transcript keeps one learning history.** Windows extended drive and
  UNC spellings, short names and physical file aliases share progress. A quick
  pass cannot restart before established final progress. Conflicting alias
  histories stay held for explicit repair rather than having cursors merged.
- **Final reviews use original source context.** Learned records retain local
  source ranges independently of journal retention. Legacy bindings are
  reconstructed from the original learning run and evidence; a repeated quote
  in another stretch does not claim ownership. Unknown or earlier sources stay
  queued for review, including when learning is disabled or stale provisional
  records would otherwise be confirmed. Quick success no longer hides an
  unfinished final review; the Learning page shows the pending counts.
- **Historical repairs are bounded and resumable.** The new history-plan and
  repair-history commands seal the selected records, transcript snapshot and
  progress. They review existing records without extracting additions, verify
  seals again inside the application transaction, retain committed receipts,
  and finish only the approved final range. See the testing guide. Update each
  computer that learns; no server or shared-database schema update is needed.

## 0.12.4 (2026-11-02)

- **Long-running Windows Codex chats stay learnable.** Finding the current
  session and waiting for its final learning pass now also check recent
  transcript event timestamps: Windows can leave an open log's modification
  time unchanged while work continues. Existing hook state and the remembered
  log help find chats that started days ago. Timestamp reads are bounded,
  helper and non-interactive sessions are excluded from current-chat lookup,
  and incomplete transcript content is still left for the next read. This is
  a client fix; it needs no server update or change to learning progress.

## 0.12.3 (2026-11-02)

- **Credential-file references keep their paths.** A key-file location such as
  `%USERPROFILE%\.ssh\id_ed25519` or `$HOME/.ssh/id_ed25519` is no longer
  mistaken for key material in a memory. The same check covers saving, shared
  memory and retrying a previously refused change, including JSON-escaped
  Windows paths. Password assignments, password flags, login commands and
  URL credentials keep their existing screening. For a change already
  refused by a server, update the server and this computer, then retry it
  with `sync --retry-rejected ID`; the memory does not need rewording or
  dismissing.

## 0.12.2 (2026-10-27)

0.12.1 was built and pushed only to the private release repository; its public push was refused over a test fixture, so 0.12.2 is the first public release with these changes.

- **Secrets are screened wherever free text is written.** Memory text, subjects
  and tags holding a secret are refused by the store itself, not only by
  `remember`, so `said_again` and `promote_rule` refuse them too (with the same
  length and markup checks). A secret in a reason, a finding, a question, a
  system's summary, a note's headline or an agent request is redacted, so
  retiring a memory saved before the screening knew its shape is never
  blocked; an agent's settle report, a forget reason and the cataloguer's and
  maintenance's text are redacted before they are cut short. The server screens
  the same columns and returns the redacted row. The detector also catches
  unlabeled AWS secrets, 64-hex keys named as keys, Slack webhooks, Telegram bot
  tokens, `.pgpass` lines, `psexec -p`, `schtasks /rp`, Wi-Fi key material from
  netsh and WLAN profiles, all-lowercase session cookies, a password given in
  prose as one plain word, and a token given after "the API token is", and no
  longer reads `pass=1078` (a test count) as a password. Review 2026-10-24,
  F-16 to F-18.
- **Sync no longer gets stuck on one row.** A row from the server this version
  cannot use (such as a newer kind of question), or one whose parent never
  arrives, is set aside whole and tried again at every sync, instead of
  failing every sync after it; an update usually lets it in. The fetch no
  longer moves past another computer's newer version of a row changed here
  and not yet sent, so a send whose answer was lost still ends with the newer
  version. A row whose parent the server refused waits with the refusals and
  goes again with its parent, instead of starting a sync after every tool
  call. Every link between shared rows (a note's memory and system, a
  question's stages, an agent request's question, system and project) is
  declared, and a newer computer asks the server to check them; 0.12.0
  computers and servers keep working as before. Review 2026-10-24, F-11b,
  F-12 to F-14.
- **Sync health is told as it is.** `doctor`, `knowitall2 server status` and
  the app always show the last sync's own problem, call a sync that has failed
  for an hour unhealthy even when the server answers, show rows set aside, and
  say "could not be reached" only when the server did not answer.
- **Background work fails once, not at every hook.** A knowledge-file refresh
  that fails records the error (doctor shows it) and waits for the next change
  to memories. The message hook reads the store opened only to read and waits
  at most half a second to record its use, as session start does, so a busy
  store never holds up a message. Review 2026-10-24, F-24, F-25.
- **An interrupted update can be finished.** The update downloads first,
  checks that the new version follows the installed one, and then puts the new
  files in at once; one cut short says the exact command that finishes it, and
  a folder with changes of the user's own names them with the way back. A
  learning model chosen in the app or with `--model` is no longer moved by an
  update. Review 2026-10-24, F-32, F-33.

## 0.12.0 (2026-10-27)

- **A correction keeps what it does not dispute.** The final pass's "correct"
  action had become its rewording action: on the installed store, 85 of the 94
  corrections made since 19 October dropped a name, number, "not" or other
  detail of the memory they corrected. The review prompt now tells the model a
  correction fixes the wrong detail and keeps every other name, number, path,
  address, command and "not" of the original, quoting the wrong part in a new
  `disputed` field; a memory that is right but could be worded better is
  confirmed, not corrected. The final pass then holds a correction that drops
  a name, number or polarity word the review did not name as wrong beside the
  original, which stands, no longer provisional (outcome "kept (correction
  would lose details)"; no question, since nothing conflicts). A correction
  that changes exactly the disputed detail replaces the original as before,
  and one that loses only ordinary words still passes.
- **One gate for every retirement and replacement.** Every path that retires an
  active memory or puts another in its place (the final pass, an agent's settle
  report, maintenance, reconciliation, tool rules, restore, remember's
  `replaces`) now goes through `Memory.supersede_checked` and
  `Memory.retire_checked`. The user's own choice always passes; anyone else
  needs evidence at least as strong, never retires the user's rules,
  preferences, decisions or requirements, and a merge, duplicate or repeat must
  keep every name, number and "not" of what it replaces. The final pass
  therefore no longer replaces or retires a provisional memory in the user's
  own words on the model's verdict (the correction stands beside it with a
  question), a merge with evidence as strong as the known memory's no longer
  drops its details, an agent's checked report settles what the user said about
  a system but not the user's decisions, and an agent's `restore` keeps the
  memory's verification and never brings back the user's own retired rule,
  preference or decision (`restore --by-user`, and the app, do that as the
  user). An agent's paraphrase of a preference no longer counts as the user
  saying it again, and `replaces` with an already-known memory is judged by
  that memory's evidence. A correction may change details but never on weaker
  evidence than what it corrects; an operation the gate does not know is
  refused.

## 0.11.8 (2026-10-18)

- **Only the source review decides whether knowledge is lasting.** Reconciliation
  now chooses new, update or repeat; it cannot discard source-approved details
  as low value or partially covered. Legacy drop decisions fail closed. Every
  duplicate still passes the detail and authority checks. This preserves source
  review decisions at the cost of potentially retaining more low-value additions;
  publication and evidence gates still apply.

## 0.11.7 (2026-10-18)

- **Reconciliation references match the shared input context.** An existing
  memory shown under one candidate can also be chosen for another candidate in
  that same call. References to memories shown nowhere still fail closed.
  Application refreshes shared targets: repeats check the current replacement,
  and updates cannot merge into an already superseded row. Evidence, authority,
  source boundaries and detail-preservation checks still apply.

## 0.11.6 (2026-10-18)

- **Recovery respects its approved source boundaries.** Final recovery slices
  review only memories whose evidence appears in that slice. Other histories of
  the same session remain excluded from duplicate and update targets. Memories
  with no retained evidence keep the existing inclusion policy.
- **A correction survives a later preliminary duplicate judgment.** It proceeds
  to the normal reconciliation and publication checks, rather than becoming
  stuck or confirming the wrong original. Later substantive retirements still
  apply. Invalid reconciliation references stay pending and identify their target.

## 0.11.5 (2026-10-18)

- **Final reviews preserve details when a proposed duplicate is incomplete.**
  Every repeat path checks technical details, all significant source words,
  evidence strength and the resolved target before retiring an existing memory
  or dropping a new candidate. Unsafe duplicate judgments keep the original.
  A confirmed original also survives a merge that omits its details; a merge
  cannot discard the new candidate's own information either.
- **Technical preservation includes flags, identifiers and code expressions.**
  Shared maintenance checks recognize assignment syntax, underscores, command
  flags, quoted code and function calls, alongside paths, numbers and polarity.
  Maintenance duplicates and merges also retain every significant source word.
- **Incomplete reviews identify the undecided memories.** Final inputs show
  earlier review states and original evidence; the last part explicitly revisits
  outstanding decisions. Missing decisions still leave the range pending.

## 0.11.4 (2026-10-18)

- **Backend allowance failures preserve pending learning.** Structured quota
  errors and session/weekly limit responses pause all automatic native model
  consumers using durable reset-aware backoff. Explicit probes remain possible.
- **Failed or incomplete final reviews never become completed progress.** Quick,
  final and recovery failures stay separate; duplicate transcripts, bounded
  reviews and malformed reconciliation cannot silently confirm unreviewed work.
- **Historical recovery is explicit and resumable.** Hash-bound manifests keep
  ordinary cursors intact, include approved failed maintenance snapshots, and
  rereview learned records without overriding user-authoritative memories.
- **Usage accounting keeps the entire active budget window** and timestamps
  calls individually. Rejected native attempts have a separate durable ledger.
- **Refused sync changes remain recoverable and visible.** Local edits are
  quarantined instead of overwritten, with safe retry/dismiss and connection
  lifecycle handling. Negative and future row revisions are rejected.
- **Database downloads stream within a concurrency limit.** Compose binds to
  loopback by default; project knowledge-file exports have per-project controls
  and location visibility. Existing hook installation safety remains enforced.

## 0.11.3 (2026-10-17)

- **Learning preserves complete statements and technical spelling.**
  caller-controlled shell arguments and file searches stay unverified.
- **Tool results survive checkpoints and restarts,** including several results
  in one transcript record and slices of the final learning pass.
- **Explicit rule promotions converge across offline computers** without
  duplicate cycles, lost authority, or stale confirmations demoting a rule.
- **Synchronization validates shared fields and question choices,** including
  canonical UTC times before applying rows, and compares legacy times as dates.
- **The application's own access keys are screened.** They are redacted and refused as memories.
- **Sync returns the canonical changes made during a push** before it
  completes. Invalid legacy questions fail safely when answered or settled.

## 0.11.2 (2026-10-16)

- **Codex gets tool rules after each shell command too.** Codex now has the
  hook Claude Code has had since 0.11.1: after a shell command, it gives the
  tool rule that command calls for (PowerShell's, not Claude Code's Bash
  tool's), or the lesson whose error text its output shows, once a chat and
  never one the briefing already gave. Replayed on the same 31 chats, tool
  rules now reach 20 of 33 quirks agents met (16 without it), 14 before the
  first try. Codex starts hooks through PowerShell, so it costs about half a
  second per shell command, which you chose to accept (2026-10-15). **Trust
  the new hook once with /hooks in Codex** (it shows as new); until then
  Codex does not run it.
- **A tool rule comes without the lessons it was made from.** After a
  command, Claude Code and Codex were given a rule and, beside it, one of
  its own source lessons with the same advice. Now a rule's source lessons
  are not given with it, nor later in that chat, nor after the briefing
  showed the rule.

## 0.11.1 (2026-10-15)

Getting what KnowItAll2 knows to agents at the moment it helps, from the
research of 2026-10-13 and your decisions that day.

- **Tool rules, before the mistake.** A tool quirk learned in two chats
  becomes one rule: the shell and program, the command pattern (such as a
  heredoc holding a backslash), the error text it explains, and what to do.
  After any shell command a rule fits, Claude Code is given it once a chat,
  even when the command did not fail; the briefing lists three. Replayed on
  31 real chats, rules reach 16 of 33 quirks agents met, 14 before the
  first try, against 3 after the failure before. Only KnowItAll2 writes
  rules, from lessons learned and checked in two chats, and a rule goes
  when those lessons do.
- **Faster hooks.** The hook after a shell command takes about 0.10 s,
  faster than 0.11.0's after a failed one. Restart Claude Code after
  updating, so it runs the new hooks.
- **Fewer, better pointers.** Branch names, addresses, KnowItAll2's own
  news, and the agent's own tools no longer set off a pointer, nor do names
  too general to mean one system. On 22 real chats: 120 pointers instead of
  178, a third of the noise, and most of the useful ones kept.
- **A project's knowledge folder holds what it uses.** Also the systems its
  documents and scripts name, the hosts its chats reach, and a file a chat
  named that the folder lacked.
- **"New since" is short and relevant.** At most three items, about the
  project or the systems the chat touched, and never what the chat itself
  taught; what a chat taught is told to it once, marked as not yet checked.
- **Tidying combines more.** Near-repeats that each hold a detail are
  combined rather than refused as duplicates, and a combined memory is not
  reviewed again at once.
- **Agents' instructions fit.** They are shorter, so Claude Code no longer
  cuts off their end.
- **News once a chat.** In the Claude desktop app, agents pass on what
  KnowItAll2 learned once a chat (your choice, 2026-10-14); later news stays
  in the app's notice, and news that needs you is always passed on.

## 0.11.0 (2026-10-14)

From a review of how KnowItAll2 works in real use, research into why it learns
poor memories, and your decisions on 2026-10-13. Replayed on ten real chats,
65% of what the new learning keeps passes every check, against 37% before.

- **Learning happens twice.** During a chat, KnowItAll2 still learns at each
  commit, and other chats see it right away, marked "from a chat still in
  progress; may change". Once the chat has been quiet for 90 minutes, or
  ends, KnowItAll2 reads the whole stretch with how it ended. It confirms
  what held, corrects or retires what the chat later overturned, adds what
  it missed, and checks each memory against the ones most like it, so it
  adds to an existing memory instead of saving a repeat. The wait is
  changeable in the app; a longer wait you had set for learning before is
  kept.
- **Your rules, your preferences, and how your projects work are told
  apart.** A rule needs your own words that make one ("make that a rule",
  "from now on"), also when an agent saves it. How you like to work is a
  preference. What you decided or required for a project is filed with that
  project as trusted project information, not as a rule for everything.
- **Memories are filed where the work happened.** Learning names the project
  a memory belongs to, and an agent's `remember` files it under the current
  project unless several projects use it. An agent's save that is close to
  something already known is answered with that memory, to add to it.
- **Less that goes out of date.** Learning leaves out status and records of
  the chat's own work; what the catalog still files as a status goes after
  a week unless confirmed.
- **Honest labels.** A memory is marked observed when a command's output
  shows its details (addresses, paths, versions), wherever the quote came
  from. A short quote counts when it is distinctive, such as "port 8443".
- **Tidying catches up and stays caught up.** Only memories that are new or
  changed are reviewed, plus a slow pass over everything once a month, so
  tidying no longer falls behind. Near-repeats that each hold a detail are
  combined into one memory that keeps every name, number, and "not", and
  can be undone. When two memories disagree, the one the evidence does not
  favour is marked and ranked lower while it is checked, and a check no
  agent takes within a week is settled by the evidence; only your own
  choices still come to you.
- **Each kind of work has its own daily calls.** Background learning,
  tidying, and filing each have their own allowance; learning from your
  work and what you start yourself never use them up.
- **Knowledge files stay on your computer.** By default no knowledge files
  are written in folders OneDrive, Dropbox, Google Drive, or iCloud keep in
  sync, nor in projects whose npm package or Docker image would carry them,
  unless they are excluded there; `doctor` says what line to add.

## 0.10.6 (2026-10-12)

From a full review of 0.10.5 on 2026-10-11, with your decisions about where
KnowItAll2 may write.

- **Knowledge files only where you work now.** A project moved to a new
  folder no longer has its old copy written: files go only to the copy of
  each project an agent last worked in (and its worktrees), and a folder no
  agent has used for 30 days stops too. KnowItAll2 takes its own files out of
  the folders it stops writing, once, and never touches them again. A
  leftover empty `.git` folder no longer counts as a repository.
- **Each project's folder holds what concerns it.** The project's own
  memories and those of the systems it uses, not everything KnowItAll2
  knows; agents still reach the rest with recall. `doctor` names projects
  that live in a folder OneDrive or the like keeps in sync.
- **KnowItAll2 tidies itself again.** Merging repeated memories had made no
  call in two weeks, because learning from your work used up the day's
  calls. Tidying now has its own few calls a day that nothing else can use,
  `doctor` says when it stalls, and `knowitall2 maintain --max-calls N`
  catches up. Background learning takes the newest chats first and sets
  aside those quiet for 14 days (`learn --catch-up` still takes them).
- **Tidying is careful with what you said.** Two memories merge only when
  they say the same thing, your own words nearly word for word; one is
  marked outdated only by a newer memory at least as well supported.
- **When you change your mind, the newer words win.** "Never squash
  commits" after "Always squash commits" replaces the old preference instead
  of counting as saying it again; which words are newer follows when you
  said them, not when the chat was learned. A preference is saved in your
  own words, counted once per chat, and one that contradicts one of your
  rules is kept and asked about.
- **A rule only from your own plain words.** "Make that a rule" counts, and
  "from now on" at the start of an instruction; "don't make that a rule",
  "as a rule of thumb", and text you pasted or quoted do not.
- **Claude Code can never be blocked by KnowItAll2.** If KnowItAll2's files
  are missing (deleted, or mid-uninstall), its hooks now do nothing instead
  of stopping every message. Uninstalling one agent no longer touches what
  the other uses, says to delete the folder only when nothing uses it, and a
  test uninstall never touches the real data home.
- **A busy memory no longer costs a new chat its briefing.** The briefing is
  read without waiting for another process that is writing.
- **Codex keeps its settings for KnowItAll2.** Settings you add to
  KnowItAll2's server entry survive an update, and uninstalling leaves
  nothing that stops Codex from starting.
- **Only checked lessons when a command fails.** The reminder after a failed
  command now uses only lessons that were observed or that you stated.
- **More passwords caught.** About 40 more shapes are kept out of memory and
  out of what learning sends to the model, among them `sqlcmd -P`,
  `redis-cli -a`, piped `ConvertTo-SecureString`, XML and Docker
  credentials, Cisco and OpenWrt passwords, and Tailscale, Vault, and Docker
  Hub tokens; placeholders and prose that only look like secrets are no
  longer flagged.
- **A leftover rule question closes.** "Should it be a rule?" questions made
  before 0.10.5 are settled as notes.

## 0.10.5 (2026-10-11)

From your review of how KnowItAll2 weighs what you say: something said once in
a chat was treated as a possible permanent rule, and KnowItAll2's questions
came up in nearly every chat.

- **What you say once is a preference, not a rule.** Learning keeps how you
  want something done as a preference, with the work it was about, and never
  asks whether it should be a rule. A rule only when you say so: "make that a
  rule", "from now on".
- **Saying it again is what makes a preference last.** When you say the same
  thing in another chat, KnowItAll2 counts it; said in three chats, briefings
  list it under "Your preferences".
- **Newer words win.** A newer statement of yours replaces an older one
  without asking, and what you said about a system gives way to what an
  agent observed. Your rules, preferences, and decisions still change only
  by your own words.
- **Questions only where they belong.** A question reaches you only in a
  chat about its project, at most two at a time and in at most two chats;
  one no one answers closes after 30 days, changing nothing. The news after
  a commit is one line and never mentions questions.
- **A lesson the model refuses to read no longer holds up the rest.** Noting
  which command each lesson is about tries a refused batch again in small
  groups, and leaves out what is refused twice.
- **A project keeps what it learned when its repository gets a remote.** A
  project is known by its folder until its repository has a remote, then by
  the remote. What was saved before now moves with it the first time an
  agent works there, on every computer (`knowitall2 rejoin` does it for
  every folder at once), and work in that folder is no longer filed under
  the old project.

## 0.10.4 (2026-10-11)

From a measurement of five days of real use (37 chats): KnowItAll2 delivered
about a third of what agents needed, and about a quarter more was in memory
but not delivered, mostly quirks met while running a command.

- **When a command fails, the agent hears what KnowItAll2 knows about it.**
  In Claude Code, after a Bash or PowerShell command fails, KnowItAll2 gives
  the agent the newest lessons about that command, such as how a tool is
  blocked or must be run here, once per command in a chat and only when the
  error points at that command. Learning notes which command each new lesson
  is about; `knowitall2 catalog --commands` does the same for the lessons
  you already have. Replayed on those five days, it spoke up about once in
  two chats, nearly always about that failure, and commands that succeed are
  not slowed down.
- **Pointers no longer follow KnowItAll2's own news.** Agents pass on what
  KnowItAll2 learned, and the pointer then named KnowItAll2's own file in
  unrelated projects: one pointer in seven, almost never read.
- **Learning no longer keeps where some work stood.** A memory saying some
  work is "not yet" fixed, deployed, or released goes out of date, often
  before anyone reads it; learning now turns such memories down.
- **Upkeep gets its share of each background run.** Learning from waiting
  chats used every call of every run, so merging repeated memories had not
  run in a week (one quirk was stored 66 times). Learning now leaves calls
  for upkeep, the catalog, and noting commands.
- **Guessed rules that need no answer no longer wait for you.** When a rule
  the learner guessed repeats or contradicts one of your own, or was about
  one piece of work, the question review forgets it or keeps it as a note.
  Making something a rule is still only yours.
- A computer closes the server's error responses once it has read them.

## 0.10.3 (2026-10-09)

Fixes from a review of 0.10.2 on 2026-10-09; each was reproduced before it
was fixed.

- **Learning stops reading once it has no calls left.** Once its calls
  for the day were used up, each background learning run still read,
  split, and screened every session waiting to be learned, only to put it
  off: about 8 minutes of work every 30 minutes on a computer with a large
  backlog. A run now stops reading as soon as no call is left, and its
  entry in the journal says how many sessions wait.
- **A computer's key is sent only to its server.** If the server's address
  ever redirected elsewhere, the agent's key went along with the request.
  KnowItAll2 now refuses redirects and says where the address points.
- **KnowItAll2's own keys and codes are kept out of memory.** An agent's
  server key, or the server's recovery or setup code, was not recognized
  as a secret, so it could be saved as a memory or sent to the learning
  model. Both are now screened like other secrets.
- **The server's admin sign-in is safe from two requests at once.** A
  recovery code used twice at the same moment worked twice, and a sign-in
  with the old password could finish just after a recovery and still get
  in. Each now counts only if the password or code is still the current one.
- **Replacing a memory with one that is already known works.** It used to
  confirm the known memory and leave the old one in place.
- **The knowledge files follow every change.** A change from another
  computer could be missed when it carried an earlier time than the newest
  memory here, and syncs, learning, upkeep, and changes in the app did not
  rewrite the files until the next chat message. Each now does when it
  finishes.

## 0.10.2 (2026-10-08)

- **KnowItAll2 looks into its questions before you see them.** From
  2026-09-28 the background catalog spent every run's calls on filing
  memories and describing systems, so its review of questions never ran:
  all 39 open questions reached you unreviewed, after the 3-day wait. Each
  run now reviews one batch of questions first. The questions list says
  what was found, marks a question no one has looked into yet, and asks
  agents to look into each one and recommend an answer before asking you.
- **A system's file has every memory that names it.** A memory is filed
  under the one system it is mainly about, and 60% of memories name another
  system too; those were missing from the other system's file and profile.
  On 2026-10-05 the iDRAC address of a failing host was filed under the
  homelab, so the iDRAC's file and profile said it was not known, and the
  agent tried the wrong iDRAC. Each file now lists, last, the memories filed
  elsewhere that name it, with where they are filed; a system's profile in
  the app shows them and counts them toward what is known, and the catalog
  sees them when it writes what is missing.
- **The catalog corrects wrong aliases.** Aliases could only be added, so
  words like "workstation" and "Docker" kept pointing to one system. When
  the catalog describes a system it now gives the complete list of names
  that mean that system and nothing else, which replaces the old list; an
  alias that is another system's or a project's name is never kept. Every
  system is described once more after the update, which cleans up the
  existing aliases.
- Finding names in text is faster (word by word instead of one large
  pattern).

## 0.10.1 (2026-10-05)

- **Fewer pointers, to files worth reading.** In the first day of 0.10.0
  agents opened the pointed file after only 8 of 45 pointers: most named
  something the work did not need. A pointer now comes only from your
  message and the agent's own words, not from every command it runs; a
  login name (`name@host`) or a folder deeper in a path or a web address no
  longer counts, though a host at the start of a path still does; and a
  file with fewer than three memories gets no pointer. Replayed on those
  chats: about a quarter fewer pointers, every one an agent followed kept,
  and more of the files that held a missed answer pointed to in time.

## 0.10.0 (2026-10-04)

Everything KnowItAll2 knows is now where agents already look: in files in
each project. Measured in real sessions, agents asked KnowItAll2 for
knowledge rarely and found about 30% of what they needed through it; given
the same knowledge as files, with a pointer to the right one, they found the
stored answer every time in a test on real failures.

- **Everything KnowItAll2 knows, as files in each project.** Every active
  memory is written to `knowitall2-known/` at the root of each project folder
  KnowItAll2 has seen: one file per system or project, how to reach it and
  where its sign-in is kept first, then how-tos, then the rest, newest first,
  and a `README.md` listing the files. Agents search it like any project
  file. Nothing is filtered or ranked: what an agent can find is everything
  KnowItAll2 knows. The files are rewritten in the background when memories
  change, here or on another computer (after a sync).
- **Git never sees it.** The folder is listed in the repository's own
  exclude file (shared by its worktrees), and a `.ignore` file lets search
  tools that follow Git's ignore rules see it. A folder or `.ignore` that
  KnowItAll2 did not write is left alone, and `knowitall2 doctor` names any
  project where your own `.ignore` hides the folder. Folders that are not Git
  repositories get no files.
- **A pointer to the right file.** When your message, or the agent's own
  commands, name a system or project KnowItAll2 knows about, the agent is
  told once in that chat which file holds what is known about it.
- **The instructions say where everything is.** The KnowItAll2 section of
  `AGENTS.md` and `CLAUDE.md`, the skill, and the briefing tell agents to
  search the folder and read the file they are pointed to, and never to edit
  it. Run the update to refresh each agent's instructions.
- **Off when you want.** `knowitall2 known --off` removes the folders and
  keeps them out; `knowitall2 known --on` brings them back;
  `knowitall2 known` writes them now. Uninstalling the last agent removes
  them.

Fixes from a second review of the whole program, a day after 0.9.0, first
prepared as 0.9.1. Each fix came with a test that fails without it.

- **A server put back from a backup no longer splits your memory.** When
  the server's memory goes back (a backup put back, or a new, empty
  volume), every connected computer notices at its next sync and sends its
  memories again, so the server and every computer end up with everything.
  Before, they silently kept different memories. A sync interrupted at the
  wrong moment also no longer leaves one memory different from the server.
- **Learning trusts less of what it reads.** A web page fetched from the
  command line, a commit or diff, or a settings file printed from a
  project's own folder no longer counts as something a command observed. A
  learned memory counts as your own words only when it says nearly only
  what you said, with no address, path, or command you did not write; text
  you pasted into a chat is not your words. A memory the model wrongly says
  it updates is left alone, and a run that hits a busy memory store keeps
  what it already learned.
- **"Learn these" works.** The app's button for catching up on past
  sessions answered with an error since the app's first version. Catching
  up now reads only the part of a session that was set aside.
- **Questions reach you.** A question handed to agents that none checked
  comes to you after a week even when learning is off, and the app lets you
  answer it. A disagreement with something you said always comes to you.
- **"Ask an agent to find these out" stays in the project folder** on
  Claude Code 2.1 or later.
- **Fewer false alarms about secrets.** "The password is shared with the
  team" and similar sentences are no longer refused as secrets, while
  passwords given to `docker login` and `smbclient` are now caught.
- **Codex's hooks stay** for a Python installed under `Program Files
  (x86)`, which 0.9.0's update removed.
- **The update undoes itself** when the new version cannot start, and two
  updates never run at once.
- **The server is cheaper to refuse**: it checks an agent's key before
  reading what the agent sends. Removing an agent frees its maintenance
  turn, and wrong setup codes are limited like wrong passwords.
- **Smaller fixes.** The catalog tries again what a short model answer left
  out instead of filing it as general for good; a project's instructions
  no longer hide one of your rules by quoting it in a "does not apply"
  sentence; the import report never shows a secret; a Codex answer that
  mentions a login no longer stops learning; the learner's state file
  stops growing for deleted sessions.

## 0.9.0 (2026-10-03)

Fixes from an outside review of the whole program. Every finding was
checked against the code, and each fix came with a test.

- **Secrets are caught in many more shapes.** Passwords and tokens under any
  key name (`DB_PASSWORD=`, `"password": "..."`), whole private keys,
  credentials in addresses, command-line password options, and more
  services' tokens are kept out of memory, the activity log, and the server.
  `doctor` lists older memories that now look like they hold a secret, and
  changes nothing itself.
- **Only you change your own statements.** An agent that asks to forget or
  replace something you said now asks you instead, and learning never
  replaces your statements on its own. `knowitall2 remember` saves what it
  is given as inferred unless `--source user` is passed.
- **Learning trusts what it saw, not what it read.** A memory counts as
  observed only when it rests on what a command printed. What came from
  documents, searches, other tools, or helper agents stays unverified, and
  what is learned from a project's documents stays with that project. A
  memory said to be in your own words must say what you said.
- **Sharing across computers never loses a change.** A sync cut short, a
  memory that arrives before its project, a reconnect, a database put back
  from an older copy, or an edit made during a sync no longer drops
  anything, and a computer's first upload finishes later if it is
  interrupted.
- **On Windows, nothing stops on an odd path or a busy file.** Hooks work in
  folders with accented names and never fail a session. Learning never runs
  through `cmd.exe`, so a Claude Code installed with npm gets its whole
  instructions, and an engine that hangs is stopped on time. Files another
  process is reading or replacing are waited for, and the learner's and
  sync's locks are free the moment their holder ends.
- **Setup leaves your files as they were.** Settings files keep their line
  endings, indentation, and escaping, and links stay links. Setup checks
  that it can finish before it changes anything. Codex hooks are left out,
  and `doctor` says why, where no Windows command can run them safely.
  `doctor` checks only the agents you set up, and reads the memory store
  without changing it.
- **The server is harder to misuse.** A HEAD request no longer breaks the
  next request on the same connection. Sign-in limits hold under many tries
  at once. After an admin reset, the setup page needs a one-time code from
  the server's log. New admin passwords are hashed at a higher cost. A
  computer whose clock runs ahead no longer wins every disagreement, and
  backups keep one copy for each of the last seven days.
- **Smaller fixes.** Old activity and use records are tidied daily, whether
  learning is on or not; the current chat's log is found quickly however
  many logs there are; requests to this computer and its own network skip
  the system proxy; output piped from the command line is UTF-8; and
  `update` runs with the Python KnowItAll2 was set up with.

## 0.8.4 (2026-10-02)

- **KnowItAll2 is public, as source-available software.** Anyone may install
  and use it free of charge on their own computers; see `NOTICE` for what
  else is and is not allowed. Installing needs no invitation or account:
  point your agent at the repository's address.

## 0.8.3 (2026-10-02)

Fixes from an end-to-end review of sharing memory across computers.

- **Memories saved after "use only the server's memory" are shared.** A
  computer that set its memories aside when connecting kept its projects
  but never sent them, so a memory saved later in one of its own projects
  waited to be sent forever. Its projects are now sent when it connects.
- **A server never stops an older computer from syncing.** Kinds of data a
  newer server shares are skipped by a computer that does not know them,
  as unknown columns already were.
- **A stopped server behind a proxy reads as unreachable.** A proxy's 502,
  503, or 504 used to read as "the KnowItAll2 server said: Bad Gateway".
- **`knowitall2 catalog` takes its turn.** Like maintenance, it waits while
  another computer sharing the memory is tidying up.
- **One guesser cannot lock everyone out of the server's page.** Failed
  sign-ins and codes are limited per address only.
- **The server backs up soon after a burst of changes**, such as a computer
  sending its whole memory, as well as daily; it answers HEAD requests; and
  `server status` and `doctor` flag a server that speaks another version.
- The documents describe what is built: the design, the summary, the
  vision, and the README.

## 0.8.2 (2026-10-02)

- **Learning prefers the official Claude Code command-line tool.** When
  Anthropic's Windows installer has put `claude.exe` in `.local\bin` in your
  user folder, KnowItAll2 uses it even from processes that started before it
  was added to your PATH. The Claude desktop app's own engine is used only
  when the tool is not installed, so the desktop app's internal folders no
  longer matter to learning.

## 0.8.1 (2026-10-02)

- **Learning works again with the Claude desktop app.** An automatic update
  of the app on 2026-10-01 moved its Claude Code engine one folder deeper,
  and KnowItAll2 no longer found it, so nothing was learned ("no Claude Code
  engine was found"). KnowItAll2 now looks a few folders deep, and passes
  over an engine whose download is incomplete.
- **`doctor` checks the learning engine.** When learning is on and its
  engine cannot be found, `doctor` (which runs after every update) says so
  and what to do.

## 0.8.0 (2026-10-02)

- **One memory for your agents on every computer, if you want it.** You can
  run a KnowItAll2 server in Docker (`deploy/`, guide in `docs/server.md`)
  and connect your agents on several computers to it. Memory still stays on
  your computer unless you choose this when your agent installs or connects
  KnowItAll2.
- **A simple page runs the server.** The first visitor creates the admin
  account and gets a one-time recovery code; the compose file can reset the
  admin if both are lost, without touching memories. Signed in, you connect
  agents with one-time codes (each agent its own), remove them, see the
  server's health, and download a backup. The server keeps a daily backup.
- **Each computer keeps working on its own.** A connected computer keeps its
  own copy of the shared memory and keeps it in step in the background, so
  briefings and searches never wait on the server, and what is saved while
  the server is down is sent when it is back. When two computers change the
  same memory, the newer change wins on both; the same memory learned on two
  computers stays one. Only one computer at a time tidies up the memory.
- **Setting up with a server.** `knowitall2 setup <agent> --server <address>
  --join-code <code>` connects before changing anything, and asks what to do
  with memories the computer already has (`--send-memories` or
  `--replace-memories`, with a backup). `knowitall2 server status`,
  `connect`, and `disconnect` change your mind later; `doctor` and the app
  show how sharing is going.
- **Memories say which computer saved them.** The memory store moves to
  schema 3 when this version first opens it (after backing it up beside
  itself). Chats that were open during the update say so once; start a new
  one.

## 0.7.0 (2026-09-30)

- **Briefings lead with what matters to the project.** Your rules about a
  system the project's memories are not about (such as gating GitLab behind
  a sign-in) are left out of its briefing with one line naming those
  systems, so recall finds them when you work there. The project's two
  newest memories from the last three days are given in full, so what one
  chat just found reaches the next one, not only a shortened headline.
- **A rule can apply everywhere.** Tag a rule `everywhere` (say it again with
  the tag) and it stays in every project's briefing, whatever system it is
  about, such as keeping every credential in your password manager.
- **News reaches a chat while it works.** When an agent searches or saves in
  KnowItAll2, the answer also says what was added for its projects since
  its briefing that it has not seen, such as a decision you made in another
  chat. Before, that waited for your next message.
- **A folder a project moved out of no longer borrows the project above
  it.** A chat opened in a folder that is now empty belongs to no project,
  instead of the repository of a parent folder. What it learns is still
  filed under the project its work was in.

## 0.6.0 (2026-09-30)

- **Learning keeps what agents need most.** KnowItAll2 now looks first for
  how systems are reached (hosts, accounts, how to run commands with
  privileges, APIs), where things live (configuration, state, data, logs,
  backups), and procedures and fixes that worked, including what shows only
  in commands and their output. It skips records of the work itself
  (releases, commit ids, test counts, "as of" states), which went out of
  date. Tested on the same excerpts before and after: 54 memories kept
  before, 67 after, with the access routes and locations that were missed.
- **Long decisions are no longer lost.** A memory may be up to 1,000
  characters, and longer knowledge is split, where before a long decision
  was turned down.
- **Fewer questions you cannot answer.** An instruction an agent wrote is
  kept as a note instead of becoming a question about your rules, and every
  question says which chat and project it came from, and when.
- **Learn from what projects keep in writing.** `knowitall2 learn --documents`
  reads each project's state file, summary, handoff, and other documents,
  and Claude Code's own notes for it, the most useful first (about two or
  three calls a project), and learns from them like a session. Documents it
  has read are not read again until they change. Documents an agent reads in
  a chat now reach learning too.
- **Past chats are no longer lost.** Chats set aside as already learned by
  another system could later be marked learned without being read; they are
  listed again under catching up, and `--max-calls` catches up the newest of
  a folder's chats first.

## 0.5.1 (2026-09-30)

- **Learning from your work never waits.** What KnowItAll2 learns after a
  commit, at the end of a session, or when you ask is learned right away,
  with no daily limit. The daily limit now holds back only background
  learning (sessions that went quiet, catching up, tidying up), which gets
  what is left of the day's total.
- **What is learned goes to the right project.** A chat opened in one folder
  often works in another project. KnowItAll2 now files what it learns under
  the project the work touched (three or more tool calls in its folder, more
  than in the chat's own), so it shows in that project's briefings.

## 0.5.0 (2026-09-30)

- **Agents can see what KnowItAll2 knows.** The briefing at the start of each
  chat now lists, after your rules and the project's key points, the
  headlines of everything else known for the project and for the systems it
  uses, by system, so the agent knows what to look up. Notes about a current
  state (counts, versions, "not yet") are left out because they go out of
  date, and a rule the project's AGENTS.md already states is not repeated.
- **Chats that stay open keep up.** When you send a message, the agent hears
  about what KnowItAll2 learned since the chat started (a line each, at most
  three), and, when the chat starts working in another project, what is
  known about that project, once. A chat that was open before this update
  gets its project's list once, at your next message.
- **Search finds what is there.** A search no longer needs half of its words
  to match. Memories are ranked by how much of the search they cover, rarer
  words counting more; a long, specific search shows the closest partial
  matches, marked as such, instead of nothing. Word endings no longer matter
  ("releases" finds "release"), and when nothing matches, the agent is told
  which words no memory mentions.
- **KnowItAll2 is part of how agents start work.** Setup adds a short
  KnowItAll2 section to your global agent instructions (Claude Code's
  CLAUDE.md, Codex's AGENTS.md): read the briefing when getting oriented,
  and look things up before working them out again. Uninstall removes it;
  nothing else in those files changes.
- **Memories can be moved to the right project.** `knowitall2 move` files
  memories that were learned in a chat opened in one folder under the
  project they are about.

Updating: in Codex, type /hooks and trust KnowItAll2's new message hook
(UserPromptSubmit). If Codex is open during the update, close it and run the
update again first. Claude Code needs nothing.

## 0.4.2 (2026-09-29)

- **Briefings and news no longer vanish over one character.** A memory
  containing a character such as "â‰¥" or "â†’" made the session-start briefing
  and the news KnowItAll2 passes to the agent fail on Windows, silently; the
  news was then counted as shown and never delivered. Hook output is now
  plain-ASCII JSON, news counts as shown only once it has been written, and
  the command line and background learning no longer fail on such
  characters either.

## 0.4.1 (2026-09-29)

- **One "not learned yet" message per chat.** When several commits in one
  chat run into the daily learning limit, you are told once that it has not
  learned yet, not once per commit.

## 0.4.0 (2026-09-29)

- **Updates reach chats that are already open.** Claude Code and Codex keep
  KnowItAll2's tools running for as long as a chat is open, which in the
  desktop apps can be days, so until now a chat kept the version it started
  with. KnowItAll2's tools now run the installed version for every request,
  so an update takes effect in open chats from their next KnowItAll2
  request, with no restart and no extra usage. Claude Code also shows new
  or changed tools at once; open Codex chats get new tools after Codex
  restarts.
- **See what was learned in the Claude desktop app.** The Claude desktop app
  does not show KnowItAll2's own messages. There, the agent now tells you in
  a line or two, at the start of its reply to your next message, what
  KnowItAll2 learned or could not do. Codex and the Claude Code terminal
  show the messages themselves, as before.

Updating: quit and reopen Claude Code and Codex once, so chats that are open
now start using the new version. After that, updates reach open chats by
themselves.

## 0.3.1 (2026-09-29)

- **Ask an agent to find these out**, once per system. On a system's
  profile, one button now starts one agent right away in the project folder
  the system is worked on in. It looks for everything that is missing at
  once, reading files only: it changes nothing and runs nothing. Each answer
  names the file it came from and quotes it, and is kept only if that quote
  really is in the file. What it cannot find is left to the agents that work
  with the system later, as before. The page shows while it looks, then what
  it found and where. It uses the same model as learning, counts toward the
  daily total, and never waits for the daily limit.
- **A better learning model.** A comparison on six real sessions showed the
  light models missing too much, and Haiku misreading some facts. Learning
  now uses Sonnet on Claude Code (it kept a third more, read facts more
  accurately, and ran faster, for about 1.4 times the usage per call) and
  Codex's everyday model at medium effort (about twice what its fast model
  kept, for about 10% more). Updating moves learning off the former default
  once and says so; you can still choose another model under Learning.
- A quote with a few words re-typed now counts as evidence for a learned
  memory, labeled inferred, so fewer good ideas are turned down; only an
  exact quote makes a memory "seen in action" or one of your rules.
- On Codex, learning switches to Codex's current everyday model by itself
  when the one it used is no longer offered.

## 0.3.0 (2026-09-29)

- **Learning as you work, and you see what it learned.** KnowItAll2 now
  learns from a session right away when a turn ends with a commit, when a
  Claude Code session ends, or when you ask your agent to learn (or it
  finishes a task you gave it). Learning runs on its own, so your agent
  never waits. When the turn ends, the session shows what was learned,
  what was turned down, or why nothing could be learned yet, such as the
  daily limit. This costs your agent no tokens.
- **What it just learned**, at the top of the Learning page, with what it
  is learning right now, and **Learn anyway** for a session that waited for
  the daily limit. The Overview shows the latest result.
- Agents now save what you tell them about a system, a method, or a rule
  right away, and say in one line what was saved.

Updating: tell your agent "update KnowItAll2". In Codex, trust the new
KnowItAll2 Stop hook once with `/hooks`.

## 0.2.1 (2026-09-29)

- **"Update KnowItAll2".** Tell your coding agent to update KnowItAll2 and it
  runs the new update script: it downloads the new version, refreshes every
  agent's setup (only what is out of date), refreshes the app's shortcut,
  checks everything, and tells you in plain words what changed and what to do.
  While Codex is open it leaves Codex's own settings alone and says so.

Updating from 0.2.0: tell your agent "update KnowItAll2 by following the
Updating section of docs/install-for-agents.md in ~/.knowitall2/app". After
that, "update KnowItAll2" is enough.

## 0.2.0 (2026-09-28)

The KnowItAll2 app, written for people who are not developers.

- **The KnowItAll2 app.** `setup` now installs it with KnowItAll2, in the
  Start menu on Windows or the applications menu on Linux. It opens as its
  own window and shows:
  - Overview: whether KnowItAll2 is working, and how much your agents used it;
  - What it knows: every system and project by area, each with a profile of
    what is known (what it is, where it is, how agents reach it, where the
    sign-in is kept, what agents can do, how-tos, rules, decisions,
    lessons), a status, what is missing, and a way to fill each gap: tell
    KnowItAll2 yourself, or ask an agent to find out;
  - Memories: each one as a plain sentence, with the exact wording on
    request; confirm, correct, forget, and restore;
  - Questions: only what is still unclear or yours to decide, in plain
    words, with a "Not sure" choice;
  - Learning: each run, every idea it considered and why it was or was not
    kept, settings, Learn now, and catching up on past sessions;
  - Activity: everything KnowItAll2 did, including problems.

  It runs only while its window is open, needs no extra software, and is
  reachable only from your own computer.
- **A catalog of what KnowItAll2 knows.** After learning, a background pass
  gives each memory a plain one-line summary and files it under the system
  it is about; each system gets a plain summary and a list of what is
  missing. It uses the same model calls and daily limit as learning.
  `knowitall2 catalog` runs it by hand.
- **Fewer, clearer questions.** KnowItAll2 settles a disagreement between
  memories itself when the evidence is clear. Otherwise the next agent
  working on that project gets an optional, look-only check (the new
  `settle` tool). Only then are you asked. Your own statements and rules are
  only ever changed by you.
- **Learning keeps far more of what it finds.** The evidence check no longer
  rejects real quotes whose punctuation the model re-typed (such as curly
  apostrophes) or that it shortened with "...". In a live sample, 11 of 14
  ideas passed instead of 4; paraphrases still fail.
- **Catching up.** `learn --catch-up` and the Learning screen learn from past
  sessions that were skipped as already covered, by project folder, with an
  estimate of the calls first.
- **Activity journal.** Everything KnowItAll2 does is kept for 90 days, and
  problems are recorded even when the database cannot be opened.
  `knowitall2 activity` shows both, and `stats` reports recent problems.

Updating from 0.1.0: pull the new version, then run `setup` again for each
agent you use, so it gets the new tool and instructions and the app is
installed. Start new agent sessions afterwards.

Known limitations:

- Systems cannot yet be renamed, moved to another area, or merged in the
  app; the catalog sometimes splits or files a system oddly.
- On Windows, when setup runs inside a packaged app such as the Claude
  desktop app, the app's shortcut starts on the desktop and adds itself to
  the Start menu the first time it is opened from there.
- The catalog's first pass over existing memories takes about one model call
  per 25 memories, plus one per 5 systems, within the daily limit.
- macOS is still not supported, and there is still no sync between
  computers.

## 0.1.0 (2026-09-28)

The first release for invited testers.

- **Memory.** A local store with full-text search. `recall` searches by
  keywords, `remember` saves one durable statement, and `forget` retires a
  memory that is wrong. Secrets are refused: KnowItAll2 stores where a
  credential is kept, never the credential itself.
- **Agents.** Claude Code and Codex are supported through one MCP server with
  six tools (`briefing`, `recall`, `remember`, `forget`, `questions`,
  `answer`), a Skill, and a session-start hook that adds the briefing to each
  new session. `setup`, `doctor`, and `uninstall` change only what KnowItAll2
  owns.
- **Learning** from finished Claude Code and Codex sessions, in the
  background. It is off until you turn it on, and it runs on the Claude Code or
  Codex engine already on your computer, with your own login.
  - Each memory must quote the session it came from.
  - Only your own words become rules.
  - Weaker evidence never replaces stronger evidence.
  - `learn --dry-run` and `--show` preview exactly what would be sent.
- **Maintenance.** After learning, groups of related memories are reviewed for
  duplicates, outdated facts, and temporary status. Nothing is deleted or
  rewritten: `history` lists every change, and `restore` undoes one.
- **Questions.** When KnowItAll2 cannot decide on its own, it asks you in rare
  batches, and your answer decides.
- **Import** from other systems, in a documented JSON Lines format.
- **Platforms:** Windows 10 and 11, and Linux, with Python 3.12 or later.

Known limitations:

- macOS is not supported.
- Memories stay on the computer where they were saved; there is no sync.
- Learning needs Claude Code or Codex on the same computer.
- Codex must be installed with its companion programs (its full package) to
  reach KnowItAll2's tools.
