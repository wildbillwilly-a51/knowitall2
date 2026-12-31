# Running a KnowItAll2 server

A KnowItAll2 server lets your coding agents on several computers share one
memory. Something Codex learns on your laptop is there for Claude Code on
your desktop. You can also use a server to [connect an application](program-integration.md).
For agents on one computer alone, memory stays local by default.

Each computer keeps its own copy of the shared memory and keeps it in step
with the server in the background, so KnowItAll2 keeps working when the
server is down: what is saved meanwhile is sent when it is back.
Relevant synced memories can also appear in
[project knowledge files](testing.md#project-knowledge-files) on each
computer.

## What you need

- A computer that is always on, with Docker and Docker Compose, such as a
  home server or a small virtual machine.
- A way for your other computers to reach it: its address on your network,
  a name in your DNS, a reverse proxy, or a private network such as
  Tailscale. That part is yours to choose.

## 1. Start the server

Copy this KnowItAll2 folder (the one holding `src/` and `deploy/`) to that
computer. Then, inside it, name the address the server comes from:

```bash
sudo python3 deploy/install_server.py --from ADDRESS
```

`ADDRESS` is one of these; whoever gave you KnowItAll2 tells you which:

- a public GitHub repository that offers server releases, such as
  `https://github.com/owner/repository`;
- an update server, such as `https://updates.example.com`. If it wants a key,
  add `--ask-key`; the key is asked for and not shown.

This downloads the newest release, checks that it is signed with a KnowItAll2
release key, and starts it on loopback port 4191 with its updater beside it.
New versions then come from the same address, with one click on the dashboard;
you can [change the address](#updating) there at any time. It needs Python 3.8
or newer and changes nothing else on the computer.

The server's folder is `/opt/knowitall2` (`--folder` names another). Its
settings are in the `.env` file there. `--bind`, `--port` and
`--trusted-proxy` set them; run the same command again with a new value to
change one. Run again, the setup keeps the installed version, and it stops rather than
replace another setup that has the same name. Keep the loopback default for first-time admin setup, then
configure [remote access](#reaching-the-server) if needed.

The ready-made releases are for ordinary 64-bit Intel and AMD computers. On
another kind, or to build the server from this source yourself, see
[Building it yourself](#building-it-yourself).

## 2. Create the admin account

When it starts without an admin account, the server prints a one-time
**setup code** in its log. The setup shows it; to see it again:

```bash
sudo docker logs knowitall2-server
```

With the default binding, open `http://127.0.0.1:4191/` on the server.
If the server has no browser, keep the default binding and open the same
address locally after starting an SSH tunnel to the server:

```bash
ssh -N -L 4191:127.0.0.1:4191 user@server
```

If the server already uses a custom binding, use its configured HTTPS
address or a tunnel to that bind address and host port. Enter the setup
code and choose a username and password. The code works once. Each start
without an admin prints a new code.

Right after, the page shows a **recovery code** once. Keep it somewhere
safe, such as your password manager: with it, "Forgot your password?" sets a
new password.

## 3. Connect your agents

Each coding agent connects with its own one-time code. On the server's page,
use **Add an agent**, give it a name such as "Laptop - Codex", and copy the
code. Claude Code and Codex on the same computer each need their own code. A
code works once, for 15 minutes.

Then, on that computer, ask the agent to install KnowItAll2 (or to connect
an installed KnowItAll2) by following `docs/install-for-agents.md`, and give
it the server's address and the code. If the computer already has memories,
the agent asks whether to add them to the shared memory or to set them aside
and use the server's.

The server's page lists the connected agents and when each last checked in.
**Remove** stops an agent's access at once; the memories it saved stay.

## Other programs

An agent's key reads and changes the whole memory. A program that is not a
coding agent, such as a console for repairing computers, gets a key that can
do only what you tick on the server's page under **Other programs**:

- **Search what you shared** lets the program find memories you shared
  with it or with all programs.
- **Add lessons** saves up to 50 new lessons a day as the program's own
  inferences. Only that program can find a new lesson in shared search
  until you change the selection. Private lessons stay out of shared search.
- **Search everything** includes every memory, even private ones. Tick it
  only for a program that keeps such answers to you.

**Add a program** shows a code that works once, for 15 minutes; enter it in
the program's own settings. Each tick can be changed later and counts from the
next request, and **Remove** ends the key at once. A program cannot download
a synchronized copy or edit existing memories. With **Add lessons**, it can
create new ones. A private lesson is still visible to agents and programs
with **Search everything**.

Under **Shared with programs**, find a memory, tick one or more programs
and choose **Share**. Change the selection with **Save**. Choosing **All
programs** includes future connections. Ticking each current program
individually excludes future ones. Removing a connection clears its
individual selections, even if you later reuse its name.

**On upgrade**, existing shares stay under **All programs**. Review them
before connecting another reader. Agents and programs with **Search
everything** can still find memories regardless of these selections.

Sharing holds for the exact words you shared. When a memory is replaced or its
words change, shared searches stop finding it until you share the new one. After
**Stop sharing**, answers a program already gave can still be there. Agents
still find the memory; tell one of them when it is wrong.

After a backup is put back, every program is without rights and every waiting
code is cancelled, because what you removed or stopped since then is back.
Look at both lists, then tick again what each program may do. A copy of the
whole data volume needs one more step; see [Putting a backup
back](#putting-a-backup-back).

See the [integration guide and executable tests](program-integration.md) for
examples of what to send to a model and what to leave out. All routes use
JSON. After joining, use the program key as a bearer token.

| Address | What it does |
| --- | --- |
| `POST /api/v1/program/join` | `{"code"}` gives `{"key", "program"}`, once |
| `GET /api/v1/program` | its name and what it may do now (`rights`) |
| `POST /api/v1/program/search` | `{"query", "everything", "limit"}` gives `{"found"}`, best first, at most 10 |
| `POST /api/v1/program/lessons` | `{"text"}` gives `{"result": "added" or "known", "id"}`; the same words again are the same lesson, and `id` is empty when it is known and outside this program’s shared search |
| `POST /api/v1/program/lessons/private` | the same, saved and not shared. It has its own address, so an older server refuses it instead of sharing it |

401 means the key is missing or invalid, 403 that it may not do this, and 400 says what was
wrong, such as a password in the text. A server without these addresses answers
404 and has to be updated.

## Reaching the server

- **Default binding.** On the server itself, use `http://127.0.0.1:4191/`.
  The default listens only on loopback. For remote access, use a tunnel, a
  proxy that can reach loopback, or the custom binding below. Use HTTPS
  or an encrypted private network between computers.
- **Custom binding.** Name the address of this computer that your clients or
  proxy can reach, and another port if you want one:

  ```bash
  sudo python3 deploy/install_server.py --bind 192.168.1.20 --port 4191
  ```

  This publishes the port on that address alone. It is kept in `.env`, so
  updates leave it as it is.
- **Through a reverse proxy** with HTTPS, point the proxy at port 4191 and
  give the setup `--trusted-proxy` with the proxy's
  address or network (for example `172.18.0.0/16` for a proxy in another
  container); name it as narrowly as you can, since the server believes the
  caller's address that address reports. The server then sees each
  caller's real address, for its limit on wrong passwords, and marks its
  sign-in cookie secure. Without the setting, every caller behind the proxy
  counts as one address, and the server notes that once in
  `logs/problems.jsonl` in its data volume. Agents use the API under
  `/api/`, with their own keys; if your proxy adds its own sign-in page in
  front of the server, let `/api/` through without it, or agents cannot
  connect. Once agents use the
  proxy's address, let only the proxy reach port 4191 (with your firewall),
  since the direct address skips the proxy's sign-in page and HTTPS. The
  server closes a connection after 120 seconds without a request; a proxy
  that keeps idle connections to it open must close them sooner (Traefik's
  default is 90 seconds), or a request it sends just as the server closes
  one can fail.
- **On the internet**, use HTTPS only. KnowItAll2 notes it when an agent
  connects over plain `http://` to anything but a private address.

## The dashboard

Signed in to the server's page, choose **Dashboard** (or open
`/dashboard/`). It looks like the KnowItAll2 app and shows every connected
computer, whether it is active, and what it is doing: learning or idle,
chats waiting, today's work, what needs you, and what it did lately. Each
computer sends this every few minutes while it syncs or its app is open; a
computer with a version before 0.14.0 is listed without a report. The
dashboard also shows the shared memory. It does not change memories: make
changes in a computer's app. The one thing it can ask of a computer is to
update (see [Updating](#updating)). A computer marked **live** opens as its own app, exactly as
it looks on that computer, read live from it; one whose app is not running
shows what it last reported, with Follow one memory built from the shared memory.

## Backups

The server makes a backup once a day, and another soon after a burst of
changes, in the `backups` folder of its data volume. It keeps the newest
backup of each of the last seven days and the three newest, so a burst never
pushes out the daily ones. **Download a backup** on the server's
page gives you a copy at any time. Copy the backups off the server as part
of your own backup routine.

The memories, the admin account, and the backups all live in the Docker
volume `knowitall2_knowitall2-data`. Recreating the container (for example
to update it) keeps them; deleting the volume erases them.

### Putting a backup back

Stop the server, replace `knowitall2.db` in the volume with the backup (and
delete `knowitall2.db-wal` and `knowitall2.db-shm` beside it, if present),
and start the server again. With the server and clients on 0.14.3 or newer,
clients can detect a restored server history, reload the shared state, and
resend changes they still have. Allow time for each computer to sync and
check its sync messages for recovery or refused changes.

A copy of the whole data volume, made outside KnowItAll2, looks like the
running server itself. After putting one back, delete the file `server-run`
in the volume before the first start. If other programs are connected, that
first start must be a version that has [Other programs](#other-programs): it
takes their rights back until you have looked, and an older one does not.

Restore detection relies on the server's stored change history. Older
clients keep their previous sync behavior, and a backup without that history
can limit recovery. Keep regular backups even when clients share the store.

## Updating

On the dashboard, **This server** shows its version. It looks for a new one
every few hours, or at once with **Check now**. Nothing is installed until you
choose **Update this server**. The updater then checks the release's
signature, backs up the data and starts the new version; the server is away
for about half a minute, and the old version is put back when the new one does
not start. **Go back** returns to the version before. It keeps everything
saved since, unless the newer version changed how the data is stored; then the
dashboard says that the data goes back too.

**Updates come from ...** on the same card opens where they come from:

- **Address:** an update server, or a public GitHub repository that offers
  server releases. With more than one, separated by commas, the next is asked
  when one does not answer.
- **Key:** only for an update server that asks for one. It stays on this
  server, is never shown again and is never sent to GitHub. Changing the
  address forgets it.

The address decides only where a release is fetched. A release is installed
only when it is signed with a KnowItAll2 release key, wherever it came from.

The server itself has no access to Docker: it writes the request into the
`updates` folder of its data, and the updater, a container without a port,
does the rest.

This updates the server only. Computers with an older or newer KnowItAll2 keep
working with it; each one uses what both understand.

### Moving a server built with `deploy/compose.yaml`

A server started with `docker compose -f deploy/compose.yaml up -d --build`
has no updater, so its dashboard does not show **This server**. Run the setup
from [Start the server](#1-start-the-server) once on that computer. Add
`--bind`, `--port` and `--trusted-proxy` if you had changed those. It takes
over the same data volume: the memories, the admin account and the connected
computers stay.

### Updating the computers

**Update all computers** on the dashboard (or
**Update this computer** on one computer's page) asks connected computers to
look for a new version at their next report. Each takes it from the release
repository it was installed from, never from the server, and one set to
**Ask me first** waits for someone to choose **Update now** there. A
computer whose version does not have this yet is updated by hand once.

## Forgot the password and lost the recovery code

In the `.env` file of the server's folder (`/opt/knowitall2`), add a line
`KNOWITALL2_RESET_ADMIN=` with any new value, such as today's date, and run
`sudo docker compose up -d` in that folder. Only the admin account is removed:
memories and connected agents are kept. The server prints a new setup code in
its log (`sudo docker logs knowitall2-server`); open the page and create the
admin again with it. Each value works once, so a value left in place does not
reset the admin again on the next restart.

## Stopping or removing the server

In the server's folder:

```bash
sudo docker compose down
```

stops it and keeps its data. Adding `--volumes` also deletes the data. Each
computer keeps its own copy of the memory either way; `knowitall2 server
disconnect` on a computer makes it keep its memory there only again.

A server started again on an empty volume has no admin and knows no agents.
Set up the admin with the setup code from its log, make a join code for each
agent, and run `knowitall2 server connect` on each computer as its sync
message says. Each computer then sends all of its memories to the new
server at its next sync.

## Building it yourself

`deploy/compose.yaml` builds the server from this source and runs it without
an updater, on any computer Docker supports:

```bash
docker compose -f deploy/compose.yaml up -d --build
```

Its settings are in that file: `KNOWITALL2_TRUSTED_PROXY`,
`KNOWITALL2_RESET_ADMIN` and the port. `KNOWITALL2_BIND_ADDRESS` in front of
the command sets the address to listen on; give the same value every time. Its
log is `docker compose -f deploy/compose.yaml logs knowitall2`.

To update it, replace the KnowItAll2 source with the new version, put your
settings back into the new `deploy/compose.yaml`, keep the project name and
the data volume, and run the same command again.
