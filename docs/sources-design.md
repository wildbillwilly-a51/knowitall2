# Linked sources: what KnowItAll2 learns without a model

The decision (2026-12-13): a user asks an agent to discover and link an outside
system that already knows the infrastructure or the work. The agent has
KnowItAll2 look at it, decides what is worth collecting, and gives KnowItAll2 a
plan. From then on KnowItAll2 polls the system on its own, with no model and no
agent involved, and what it reports becomes part of what KnowItAll2 knows: in
the Inventory, in recall, and on every computer of that deployment.

It is a universal capability, not a list of supported products: an agent links
a new kind of system without any development work in KnowItAll2. Any HTTP read API is linked with a **recipe** the agent writes as data. LibreNMS
also has a connector in code, written before recipes existed.

The goal: KnowItAll2 should already have the facts on hand, instead of an agent
rediscovering them with work each time. A work deployment of KnowItAll2 (its own
database and server, never synced with a home one) links the work systems
(firewall manager, configuration backups, the work GitLab); nothing specific to
any site is built in.

## The rule that keeps it safe

The agent decides what to collect, but never writes what runs on a schedule as
code. A recipe only chooses among reads: GET requests on the linked server,
under the address it was linked at, and how to pick values out of the answers.
KnowItAll2 checks every recipe before it runs and every request as it is sent.

- **The account is the boundary.** Link with a read-only account. KnowItAll2
  sends only GET requests and refuses requests whose own words ask for a change
  (delete, restart, commit, `action=set`, an XML `<request>` or `<set>`
  command…), but some APIs act on a GET (PAN-OS's XML API does), so that check
  catches mistakes, not intent.
- **One fixed sign-in.** vCenter needs a session: `auth: vcenter` posts the
  user's account to `/api/session` (or the older `/rest/com/vmware/cis/session`).
  A recipe cannot choose a POST.
- **Nothing raw is kept.** Only the values a recipe extracts are stored, and
  every one is redacted. Fields and attributes named like passwords, tokens,
  keys, communities or credentials are removed from a JSON or XML answer before
  anything selects from it, so a wildcard or a parent element cannot carry one.
  An answer that repeats the credential is not used, and errors never quote a
  query string or the credential. In text, every line that
  mentions one, certificate and key blocks, and long encoded runs are dropped
  before anything reads the text, probes included. Names and keys are redacted
  too.
- **Same server only.** Paths only, never URLs; redirects are not followed;
  next-page links must stay on the server and under the linked address; values
  filled into a path are URL-encoded.
- **Bounded.** Each read runs in its own process and is stopped at its
  deadline (10 minutes by default, 30 at most), so a slow server or a costly
  pattern cannot hang the app. A poll makes at most 3,000 requests, reads at
  most 300 MB and 50,000 items, and keeps at most 5,000 records. Patterns are
  limited to 300 characters, see lines of 400 at most, and may not nest a
  repeat inside a repeat.

- **Credentials stay with the user.** See "Credentials" below.

## Credentials

Use a dedicated, read-only account for each system. Where the system has API
tokens that do not expire (LibreNMS, GitLab, NetBox, PAN-OS keys), use one.
Where it only opens sessions from a user name and password (vCenter), use an
account whose password does not expire; `auth: vcenter` opens a session with it
at each poll. Keep it in the password manager the user already uses.

`knowitall2 source credential <id>` sets where it comes from:

- **Typed** (no option): kept in `~/.knowitall2/sources/<id>.secret`, readable
  by the user only.
- **A command** (`--command PROGRAM ARGS…`, last on the line): run at every use
  (poll, probe, test, discover), unattended and without input, within 30
  seconds (counted against the read's deadline); if it is stopped, so is
  everything it started (a job object on Windows, its process group
  elsewhere). Its output, without one final
  line ending, is the credential; it must be one line. Any password manager or
  secret store with a command line works: `bw get password <item id>`
  (Bitwarden or Vaultwarden, with an unlocked session such as `BW_SESSION` in
  the app's environment), `op read op://Vault/Item/field` (1Password),
  `pass show path`, `security find-generic-password -w -s name` (macOS),
  `powershell -NoProfile -Command "Get-Secret name -AsPlainText"` (PowerShell
  SecretManagement), `vault kv get -field=token path`, or an SSH command to a
  host that holds the vault. The program is found when it is set and kept as a
  full path, because the app's PATH may differ from a terminal's. On Windows a
  `.cmd` or `.bat` program is refused if its arguments hold a character cmd.exe
  would read itself.
- **An environment variable** (`--env NAME`) of the program that polls: for
  servers and containers.
- `--username USER` before `--command` or `--env`, for basic and vcenter
  sign-in: the command or variable then gives the password alone.
- `--check` gets it now, as a poll would, and says whether that worked. The
  command's own error output is shown only to a person at a terminal (never to
  a program reading the output, such as an agent), with the value and lines
  that look like secrets removed. It runs in the terminal's environment, which
  may differ from the app's. Setting a `--command` tries it first: if it fails,
  nothing changes.

Nothing is stored for a command or a variable, so a rotated credential is
picked up by the next read. Only the command line sets a source, never the
agent tool: a client with only the tool (a chat connector, for example) cannot
make the poller run a program, or bind a stored secret to a server it chose.
Once a link has a credential, the tool cannot change how it signs in either.
Agents see whether a credential is set and, for a command, the program's name;
the full command is shown only on the computer. Errors never quote what a
command printed. The value is kept out of everything agents are shown and
everything stored; a program the user's account can run, an agent with a
shell on that account can run too, so this is not a wall against the account
itself.

Every answer is refused if its body or headers repeat the credential, the
password part of a `user:password`, or a vCenter session the sign-in opened,
in plain, escaped, URL-quoted, base64 or HTML-entity form. The worker checks
its whole answer (results and errors) the same way before it leaves the
worker, where the session is still known, and the app checks it again.

## The flow

1. `sources` tool, action `add` with `type` `http`, the `url` (a base path is
   allowed) and `auth`: `none`, `header {name, prefix}`, `bearer`, `basic`,
   `query {name}` or `vcenter`. A self-signed certificate is pinned and shown.
   Adding the same address again changes `auth`.
2. The credential is set from a terminal with `knowitall2 source credential
   <id>`, never through the agent tool (see "Credentials" below): typed by the
   user (an API token, or `user:password` for basic and vcenter), or read at
   each use from the user's password manager (`--command`) or an environment
   variable (`--env`).
3. `discover`: for a web API, the recipe guide (`sources/recipe.py` `GUIDE`),
   the Inventory fields and the kinds of records.
4. `probe` a path: status, content type, whether a next-page link header is
   present, and the answer's structure and types (JSON paths, XML element paths
   with attributes), with the paths it never read because their names look like
   secrets. Sample values only for the paths asked for (`show`, read from the
   items at `items`). For text, the cleaned lines. Probe and test answers are
   redacted like stored values.
5. `test` a recipe: it reads the follow-ups of only 3 items and 2 pages, stores
   nothing, and answers with counts per request, three sample records, and the
   fields and details that never filled.
6. `link` with the recipe: it is checked, then polled once, and only when that
   poll succeeds does it become the link's plan. A recipe that fails leaves the
   link as it was, and `list` says why. An agent's tool call is stopped after
   two minutes, so from the tool the first poll is queued for the app's loop
   (within a minute); `knowitall2 source link` waits for it. Probe (60 seconds)
   and test (90 seconds) end before the tool call would.
7. The app (`app/server.py`, `_sources_loop`) checks every minute and polls each
   linked source when its interval has passed (5 to 1,440 minutes, 30 by
   default), or when an agent asked (`poll`). One poll at a time on each
   computer: `sources/poll.lock` holds its owner's process id, so a lock left by
   a process that ended is taken over at once, and any lock older than the
   longest deadline is too. Unlinking waits for the lock, so a running poll
   cannot write for a link that is gone. `knowitall2 source poll` polls now.

## Recipes

```json
{"recipe": 1, "label": "Firewall manager", "interval_minutes": 60, "deadline_minutes": 10,
 "requests": [
   {"name": "firewalls", "path": "/api/", "format": "xml", "items": "result/devices/entry",
    "params": {"type": "op", "cmd": "<show><devices><all/></devices></show>"},
    "expect": {"{@status}": ["success"]}},
   {"name": "interfaces", "for_each": "firewalls", "path": "/api/", "format": "xml",
    "items": "result/ifnet/entry",
    "params": {"type": "op", "cmd": "<show><interface>all</interface></show>", "target": "{serial}"}}],
 "records": [
   {"set": "firewalls", "from": "firewalls", "kind": "device", "key": "{serial}", "name": "{hostname}",
    "fields": {"ip": "{ip-address}", "model": "{model}", "os": "PAN-OS {sw-version}"},
    "details": {"HA": "{ha/state}"},
    "tables": [{"title": "Interfaces", "from": "interfaces",
                "columns": {"Interface": "{name}", "Zone": "{zone}", "Address": "{ip}"}}]}]}
```

- **Requests** run in order. A follow-up (`for_each`) runs once for each item
  of a first-level request, with that item's values in its path and
  parameters; there is one level of follow-ups. A `single` follow-up adds
  values to its item (`{detail.x}`); the others become tables, or record sets
  of their own (each item with `{parent.x}`, such as a host's VMs).
- **Formats** are stated, never guessed: `json` (dotted paths, `*` for every
  value of an object with `{_key}`, a list's field gives every value), `xml`
  (element paths and `@attributes`; DOCTYPEs and entities are refused) and
  `text` (`blocks`: a line and the indented lines under it, as in switch
  configurations; `lines`; or the whole answer as one item, with `values`
  patterns).
- **Pages**: a page parameter, or a next link from the answer or the `Link`
  header. A list longer than `pages.max` or `max_items` fails the poll instead
  of being cut, because a partial list would mark the rest gone.
- **Records** have a `set` name, a `kind` (device, server, service, network,
  project, software, other), a `key` unique within the set (a duplicate fails
  the poll), a name, an optional site, Inventory `fields`, `details` and
  `tables`. Templates take filters: `|day |lower |upper |first |count |trim
  |speed |bytes |mac |since |map:a=b,*=c`; a list of templates uses the first
  that renders.
- **Volatile values** (uptime, counters, last-polled times) make every poll a
  change; the guide says to leave them out or reduce them with `|since` or
  `|day`, and linking warns when most records changed.

## What is kept

One row per record in the synced `observations` table (schema 4): `id` (`obs-`
plus a hash of the link, the set and the key; LibreNMS's rows keep the link and
key), `source`, `origin` (the link), `name`, `system_id` (the matched known
system or null), `data` (JSON: fields, details, tables, kind, site, source
label, history), `changed_at`, `seen_at` (local only, so unchanged polls send
nothing to sync) and `gone_at`.

- The snapshot is redacted and trimmed to 15,500 characters (the longest tables
  give up their last rows first, then details, then long values) before it is
  compared with the stored one, so an unchanged source writes nothing however
  large it is. With its history it stays under sync's 20,000-character limit.
- When a field changes, a dated line goes into its history ("Operating system:
  linux 6.8 → linux 6.11"), 12 at most.
- Records are written only after the whole source was read. A failed request,
  an empty answer, an items path that is not there (an error page instead of a
  list), a server that answers the same page twice, an item with no key or no
  value for a path, a page limit, an `expect` that does not hold, a duplicate
  key or the deadline fails the poll, and nothing changes: no record is marked
  gone. An empty list that is there is a real empty answer.
- Devices and servers are matched to the systems agents know, by name first
  (host name, sysName, display name, and the short name before the first dot
  unless the record has a site), then by address, only when exactly one
  system fits, and only when no other record of the same poll fits that system
  too (the same switch name at two sites). Networks, projects and the rest are
  never matched to a server.

## Where it shows

- **Inventory list**: a Status column (Up or Down, from the poll); Networks and
  Projects tabs once a source reports them; a Site column and a site picker
  once records have sites. The IP and OS come from the poll when a source has
  them. A record only a source knows gets its own row (`obs-…`).
- **Inventory record**: fields agents never mentioned are filled from the poll
  and marked "polled by …". A "Reported by …" section shows the polled fields,
  details, tables and what changed.
- **Recall**: a search that names a system, or a record's name or address, adds
  "What linked sources report about it", one line for each, with its kind and
  site.

## LibreNMS (connector in code)

API `/api/v0` with header `X-Auth-Token`. Collections: devices (always),
addresses (`/devices/{id}/ip`), ports (`/devices/{id}/ports`, with fixed
columns, loopbacks and tunnels skipped, 96 at most), neighbors
(`/resources/links`), services (`/services`), and open alerts (`/alerts?state=1`).
Suggested fields: hostname ← sysName, ip ← ip, os ← os + version,
model ← hardware, serial, location, type, role ← purpose. Disabled and ignored
devices are skipped unless the plan says otherwise. Create the token in
LibreNMS under Settings → API → API Settings, preferably for a read-only user.
It could be written as a recipe now; it stays in code because it works and its
tests cover it.

## Systems a recipe can read, and what it cannot

Tested with fake servers in `tests/test_source_recipes.py`: a paged JSON API
(GitLab's shape: projects and their latest pipeline), an XML API with a key
(PAN-OS/Panorama's shape: managed firewalls and their interfaces) and a
configuration backup server (Oxidized's shape: `nodes.json` and each
configuration as text, reduced to facts). Not yet run against the real ones.

- vCenter (run against a real vCenter 8, 2026-12-14): `auth: vcenter`, then
  `/api/vcenter/vm` with each VM's guest identity as a follow-up (a
  powered-off VM answers 503, so it lists `missing_ok: [404, 503]`), hosts with
  their VMs as a table, datastores and networks. The recipe is
  `docs/recipes/vcenter.json`: link it with `source link <id> --plan
  docs/recipes/vcenter.json`, or adapt it.
- LibreNMS (its built-in plan, run against a real LibreNMS 26.5): a token
  of a user with the global-read role.
- NetBox, Proxmox, TrueNAS, TacticalRMM and most REST APIs: a token header and
  JSON.
- Not readable: APIs that need a POST to read (GraphQL, SOAP), sign-ins other
  than the ones above (OAuth flows, cookies), and standalone ESXi (no REST API;
  manage it through vCenter).
