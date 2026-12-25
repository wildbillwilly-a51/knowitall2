# Running a KnowItAll2 server

A KnowItAll2 server lets your coding agents on several computers share one
memory: something Codex learns on your laptop is there for Claude Code on
your desktop. You only need one if you use agents on more than one
computer; otherwise KnowItAll2 keeps memory on your computer, as it does by
default.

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
computer, then, inside it:

```bash
docker compose -f deploy/compose.yaml up -d --build
```

This builds a small image and starts the server on loopback port 4191.
Keep this default for first-time admin setup, then configure
[remote access](#reaching-the-server) if needed.

## 2. Create the admin account

When it starts without an admin account, the server prints a one-time
**setup code** in its log. Show the log with:

```bash
docker compose -f deploy/compose.yaml logs knowitall2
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

## Reaching the server

- **Default binding.** On the server itself, use `http://127.0.0.1:4191/`.
  The default listens only on loopback. For remote access, use a tunnel, a
  proxy that can reach loopback, or the custom binding below. Use HTTPS
  or an encrypted private network between computers.
- **Custom binding.** Set `KNOWITALL2_BIND_ADDRESS` to the host interface
  your clients or proxy can reach. For example:

  ```bash
  KNOWITALL2_BIND_ADDRESS=192.168.1.20 docker compose -f deploy/compose.yaml up -d --build
  ```

  This publishes the port on the specified address alone. Set the same value
  each time you run `docker compose up`, including updates and admin resets.
  To change the host port, edit the published port under `ports:` in
  `deploy/compose.yaml` and use it in your URLs, proxy, and tunnels.
- **Through a reverse proxy** with HTTPS, point the proxy at port 4191 and
  set `KNOWITALL2_TRUSTED_PROXY` in `deploy/compose.yaml` to the proxy's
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

Restore detection relies on the server's stored change history. Older
clients keep their previous sync behavior, and a backup without that history
can limit recovery. Keep regular backups even when clients share the store.

## Updating

Replace the KnowItAll2 source with the new version. Reapply your local
`deploy/compose.yaml` settings, such as a custom port or trusted proxy, to
the new file. Keep the same Compose project name and existing Docker data
volume. Supply the same custom bind address if you used one. Run
`docker compose -f deploy/compose.yaml config` to check the resolved
configuration, then rebuild:

```bash
docker compose -f deploy/compose.yaml up -d --build
```

Computers with an older or newer KnowItAll2 keep working with it; each one
uses what both understand.

This updates the server only.

A server can also be updated from its own dashboard, when its image comes
with an updater beside it (the App Updates framework: a product file at
`/etc/app-updates/product.json` in the image, whose `data_layout_file` is
`data-layout.json`, and an updater container that shares the data volume). The dashboard then shows **This server** with its
version, **Check now**, **Update this server** when a newer version is out,
 and **Go back** to the version before. The server itself has no access to
Docker: it only writes the request into the `updates` folder of its data. The
updater checks the release's signature, backs up the data, starts the new
version, and puts the old one back when the new one does not start. Going back
keeps everything saved since, unless the newer version changed how the data is
stored; then the dashboard says that the data goes back too. The setup in
`deploy/` has no updater, so its dashboard does not show this.

**Update all computers** on the dashboard (or
**Update this computer** on one computer's page) asks connected computers to
look for a new version at their next report. Each takes it from the release
repository it was installed from, never from the server, and one set to
**Ask me first** waits for someone to choose **Update now** there. A
computer whose version does not have this yet is updated by hand once.

## Forgot the password and lost the recovery code

In `deploy/compose.yaml`, set `KNOWITALL2_RESET_ADMIN` to any new value, such
as today's date, and restart with the command above. Only the admin account
is removed: memories and connected agents are kept. The server prints a new
setup code in its log (`docker compose -f deploy/compose.yaml logs
knowitall2`); open the page and create the admin again with it, then empty
that line. Each value works once, so a value left in place does not reset
the admin again on the next restart.

## Stopping or removing the server

```bash
docker compose -f deploy/compose.yaml down
```

stops it and keeps its data. Adding `--volumes` also deletes the data. Each
computer keeps its own copy of the memory either way; `knowitall2 server
disconnect` on a computer makes it keep its memory there only again.

A server started again on an empty volume has no admin and knows no agents.
Set up the admin with the setup code from its log, make a join code for each
agent, and run `knowitall2 server connect` on each computer as its sync
message says. Each computer then sends all of its memories to the new
server at its next sync.
