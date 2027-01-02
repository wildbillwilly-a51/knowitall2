# One headless client for Codex CLI and Claude Code

The reference image runs both integrations as uid 1000 on Linux x86-64. Each
CLI gets its own registration on the [shared server](server.md). Both see
one local memory and can read both keys. Use one private home per trusted
user, one running container per home, a stable hostname and local storage
with SQLite locking. Do not mount a desktop profile or share the home
between tenants. No GUI, desktop sign-in, listener or Docker socket is needed.

## Build and start

From a clean checkout of a reviewed commit, with Docker and build access
to the base images, npm and PyPI, run the following in a POSIX shell.

```sh
docker build -f deploy/client/Dockerfile -t kia-client:local .
docker volume create kia-home
```

On the server create two distinct one-use join codes (valid for 15 minutes).
Use a secret manager to put each in its own plain UTF-8 file named
`codex` or `claude-code` outside the build context. Set `JOIN_DIR` to
their absolute directory, readable only by the runtime user. Do not put
codes in arguments, environment variables, logs, images or source control.
Set `SERVER` to the HTTPS URL without credentials. The image needs to
trust its certificate. Plain HTTP requires `KNOWITALL2_ALLOW_HTTP=1` and
exposes keys and memory on the network. Reserve that for isolated tests.

```sh
docker run --rm --init --hostname coding-01 -v kia-home:/home/agent \
  --mount "type=bind,src=$JOIN_DIR,dst=/run/secrets,readonly" \
  -e KNOWITALL2_SERVER="$SERVER" kia-client:local knowitall2 headless init

docker run -d --init --name coding-01 --hostname coding-01 \
  --restart unless-stopped -v kia-home:/home/agent \
  -e KNOWITALL2_SERVER="$SERVER" kia-client:local
tries=0
until docker exec coding-01 knowitall2 headless ready; do
  tries=$((tries + 1))
  if [ "$tries" -ge 30 ]; then echo "Check client status" >&2; exit 1; fi
  sleep 2
done
```

After successful init retire the secret files. For a fully automated first
start, mount them on the second command and omit the first. Remove that
mount at recreation. The worker runs init every start, reads files only
for missing keys, and refreshes owned registrations, instructions, skills
and hooks before syncing. `KNOWITALL2_JOIN_DIR` overrides the file directory.
Keep the entire home private, including backups. It contains both CLI
profiles, transcripts, `.claude.json`, `.knowitall2/knowitall2.db`, learner
settings and owner-only server keys under `.knowitall2/server/keys`.

If the second join fails, repeat init with just that agent's fresh code.
If interrupted before the first connection record is durable, revoke any
orphan registration on the server, preserve the old volume and retry with
an empty one and new codes. Restore missing or corrupt state from a stopped
backup. Never switch a volume to a different server. Resolve an existing
local memory separately with its owner. Init never chooses to upload or
replace it. A revoked key needs a new registration. Remove that agent's
revoked key from the stopped profile after backing it up, then repeat init
with that agent's new code.

After both registrations exist, a bad CLI config can fail readiness
without stopping sync. Stop a looping container first. Back up the stopped volume and repair its files
with a one-off shell, for example
`docker run --rm -it -v kia-home:/home/agent kia-client:local sh`.
Then repeat init without secret mounts and restart. A local sync error
is retried and repeated failures let the heartbeat expire. A server
outage alone leaves local health intact.

## Running sessions

The default process is `knowitall2 headless run`. Start the CLIs separately
in that container as the same user in a mounted work directory. Supply
their own supported runtime authentication when running model sessions.
KnowItAll2 never signs in for them. For example, with a project mounted at
`/work`, use `docker exec -it -w /work coding-01 codex` or replace `codex`
with `claude`. Never expose untrusted projects to this account.

Each CLI launches its own local stdio MCP server. When a session has no
automatic briefing, the installed instructions ask the agent to call
`briefing`. For deterministic unattended delivery the host can capture
`knowitall2 brief --project-path /work` privately and supply it once as
session context. Do not log it. Native hook execution depends on client
trust and session mode. Codex user hooks need approval in `/hooks`.
Claude Code may withhold MCP or hooks in untrusted folders. No trust
entries are fabricated. Readiness checks configuration and MCP, not
whether a particular session ran a hook.

- Docker checks `headless live` for a running worker, recent heartbeat,
  local database and registrations. `headless ready` also checks setup,
  MCP handshake, sync status and both authenticated server connections.
  Wait for the first sync. Exit 0 means success. Inspect failures privately
  with `knowitall2 server status` and `knowitall2 sync --rejections`.
  Desktop shortcut checks in `doctor` do not determine container health.
- The worker syncs immediately and every minute after each pass
  (`--interval 5` to `300` seconds). A disconnected client with an
  initialized home keeps working. Writes wait locally and retry even
  without an open chat. Alert and inspect on failed health checks. Drain
  active sessions before restarting or stopping the container. Restarting
  ends exec sessions and cannot repair damaged identities. Docker alone
  does not restart an unhealthy process. Hooks, tools and learning can
  also initiate sync using the saved server and an available key, even
  while the worker refuses an incomplete profile. Both agents share one
  queue. Either key can carry changes made by both agents.
- Learning defaults off. With explicit consent, run
  `docker exec coding-01 knowitall2 learn --enable`. Check with
  `learn --status` and withdraw with `learn --disable`. The choice
  persists. The worker uses the existing throttle and lock. Learning
  needs signed-in engines and their normal sandbox support, may consume
  plan usage and sends eligible material to the provider. Existing
  exclusions such as Codex exec and Claude sdk sessions still apply.
  Do not assume chats launched by another application are eligible.

### Host signal for automatic upkeep

Native interactive prompt hooks already report activity. Where a host
handles user turns itself, run one of these commands as the learner's
user in the same container and data home when a person submits a prompt
to that agent. Use the provider that actually receives the turn.

```sh
knowitall2 note-prompt codex
knowitall2 note-prompt claude-code
```

Pass only the agent name. Skip background runs, retries, tool messages
and session restores. Treat the signal as best effort and keep chat
delivery independent of it. The command records an empty local file's
modification time when learning is enabled. It starts no learner or
model call and changes no settings, consent, transcript eligibility
or budget. Check support with `knowitall2 note-prompt --help` before
using it on older clients.

Keep source routing on for automatic switching. Leave the main engine
as the idle default. `knowitall2 learn --status` shows the local choice
for the next shared turn. Only the computer that gets the turn and
syncs successfully may use it. This signal never makes an SDK or exec
transcript eligible for learning.

## Embedding and upgrades

Install the package at image build time with Python 3.12+ outside the
persistent home. On a Python 3.11 host image, add a separate 3.12+
interpreter with a stable absolute path and put its environment on PATH.
A 3.11 virtual environment is insufficient. Include Git and both CLIs.
Use a real init to reap children. An existing supervisor can run
`headless init` before sessions and manage `headless run` as a foreground
child with restart backoff and SIGTERM on shutdown. The worker does not
own the sessions. Keep HOME, PATH, hostname and any overrides
(`CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `KNOWITALL2_HOME`) consistent for
all processes and persist those directories. Use absolute paths.

Record the exact image ID and retain that image for rollback.
Upgrade by rebuilding from the desired revision. The packaged client
does not use the desktop Git updater. Stop sessions and the worker,
snapshot the complete volume securely, then recreate using the new
image, same home and hostname, without codes. Check readiness and a
known recall before admitting work. Store upgrades preserve a database
copy before schema migration. For rollback, stop the new image and use
the old image with the matching pre-upgrade volume snapshot. Preserve
later writes for reconciliation before reverting.

## Isolated verification

```sh
python3 deploy/client/smoke.py kia-client:local
```

Pass an optional second image tag to start from an older compatible
headless build. The test needs Docker with an internal bridge network,
readable container logs and Linux procfs. It creates a disposable real
server and client, publishes no ports, uses synthetic state, and removes
its containers, volumes and network. It checks two server identities,
idle pull, restart, offline write, recreation without codes, delivery,
CLI config discovery, both stdio launches, briefing and recall, both
SessionStart commands, Codex app-server calls, Claude Code tool discovery,
opt-in learner wakeup, session survival during a missing key, sync during
config damage, repair and SIGTERM.
With a compatible second image it also checks same-schema rollback.
It uses no provider sign-ins. Actual model turns, automatic hook delivery inside a trusted session, extraction by a
model, cross-schema rollback and AgentLab integration remain unverified.

## Optional AI helpers on a client

Add a separate persistent secret mount to the long-running **client** command
above, before the image name. Set `HELPER_FILE` to an absolute path to a
readable, single-line key file supplied by the user's credential manager.
Leave the shared server unchanged. The join-code mount is temporary and
independent.

```sh
--mount "type=bind,src=$HELPER_FILE,dst=/run/kia/openai,readonly" \
-e KNOWITALL2_OPENAI_API_KEY_FILE=/run/kia/openai
```

Use the same container, uid and persistent home as learning. An agent can
check status, configure the two jobs and run a synthetic token count without
putting the key in a command. Replace the example $2 monthly allowance
with the amount you authorize. Enabling helpers does not turn learning on.

```sh
docker exec coding-01 knowitall2 helpers status
docker exec coding-01 knowitall2 helpers configure --quick gpt-5.6-luna --quick-effort high --filing gpt-5.6-luna --filing-effort high --fallback on --limit-usd 2
docker exec coding-01 knowitall2 helpers test
docker exec coding-01 knowitall2 helpers configure --enabled on
docker exec coding-01 knowitall2 helpers configure --enabled off
```

Use `--quick agent` or `--filing agent` to leave either job native. The switch
retains both preferences. The client resolves the file at call time. Recreate
a container if replacing a bind-mounted file changes its inode. With a missing
mount the configured file source stays unavailable, even if an environment
key exists. Reuse the home to keep preferences, allowance and receipts.

An embedding host such as AgentLab can invoke the same CLI inside each user's
client after upgrading its bundled KnowItAll2. Check for JSON `version: 1`
on `helpers status`. Read `preferences`, `active`, `key_source`, `key_available`,
`pauses` and `recent`. The client reports `month_utc` and `resets_at` for its
monthly limit. Estimated `used_usd` includes `developer_usd`, `unknown_usd`
and `reserved_usd`. Confirmed `complimentary_usd` is separate.
`remaining_usd` is the local allowance left for reservations. Amounts are
null when accounting is unavailable. A failed command exits nonzero. Never write the configuration file from the host or send credentials
to the shared server. The older 0.37.1 bundle has no helper command.
