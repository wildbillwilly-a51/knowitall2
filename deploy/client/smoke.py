"""Run against a newly built reference image on a disposable internal Docker network."""

import subprocess
import sys
import time
import uuid
from pathlib import Path

prefix = "kia-" + uuid.uuid4().hex[:12]
server, client = prefix + "-server", prefix + "-client"
home, codes = prefix + "-home", prefix + "-codes"
image = sys.argv[1]
previous = sys.argv[2] if len(sys.argv) > 2 else image


def docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, timeout=90, capture_output=True, text=True)


def inside(container, *args, check=True):
    # Some remote Docker transports lose attached exec output and exit codes.
    # Wait for an atomic completion receipt, including for expected failures.
    tag = uuid.uuid4().hex
    script = ('tag=$1; shift; "$@" >/dev/null 2>/tmp/check.err; rc=$?; '
              'echo "$tag $rc" >/proc/1/fd/1')
    docker("exec", "-d", container, "sh", "-c", script, "check", tag, *args)
    deadline = time.monotonic() + 80
    while True:
        time.sleep(.4)
        lines = docker("logs", container).stdout.splitlines()
        receipts = [line.split()[-1] for line in lines if line.startswith(tag + " ")]
        if receipts:
            result = subprocess.CompletedProcess(args, int(receipts[0]))
            break
        if time.monotonic() > deadline:
            raise TimeoutError(container)
    if check and result.returncode:
        docker("exec", "-d", container, "sh", "-c",
               "grep -E '^  File |^AssertionError|^[a-zA-Z.]+Error:' /tmp/check.err | cut -d: -f1 >/proc/1/fd/2")
        time.sleep(.5)
        raise RuntimeError(f"{args[0]} failed in {container}")
    return result


def wait_for(container, *args):
    for _ in range(12):
        if inside(container, *args, check=False).returncode == 0:
            return
        time.sleep(1)
    inside(container, *args)


# No desktop, sign-ins, user files, published ports or external network. Codes
# never leave the temporary volume. The server database stays in its container.
start = """
from pathlib import Path
from contextlib import closing
from knowitall2.server.web import KnowItAll2Server
from knowitall2.server import accounts
server = KnowItAll2Server(Path('/tmp/server'), host='0.0.0.0', port=4191)
if not Path('issued').exists():
    with closing(server.open()) as store:
        for name in ('codex', 'claude-code'):
            Path(name).write_text(accounts.new_join_code(store, name, now=server.clock())['code'])
    Path('issued').touch()
server.serve(poll_sources=False)
"""
server_store = """
from knowitall2.server import open_store, accounts
from knowitall2.memory import Memory
from pathlib import Path
store = open_store(Path('/tmp/server/knowitall2.db'))
"""
local_store = """
from knowitall2.store import Store
from knowitall2.paths import database_path
from knowitall2.memory import Memory
store = Store.open(database_path())
"""


def launch(build):
    docker("run", "-d", "--init", "--network", prefix, "--name", client, "--hostname", "fixture",
           "-v", home + ":/home/agent",
           "-e", "KNOWITALL2_SERVER=http://" + server + ":4191", "-e", "KNOWITALL2_ALLOW_HTTP=1",
           "-e", "KIA_SYNTHETIC_PROBE=1", build, "knowitall2", "headless", "run", "--interval", "5")
    wait_for(client, "knowitall2", "headless", "live")


def check():
    docker("network", "create", "--internal", prefix)
    docker("run", "-d", "--init", "--no-healthcheck", "--network", prefix, "--name", server,
           "-v", codes + ":/home/agent", image, "python", "-c", start)
    wait_for(server, "test", "-f", "issued")
    setup = docker("run", "-d", "--init", "--network", prefix, "--hostname", "fixture",
                   "-v", home + ":/home/agent", "-v", codes + ":/run/secrets:ro",
                   "-e", "KNOWITALL2_SERVER=http://" + server + ":4191", "-e", "KNOWITALL2_ALLOW_HTTP=1",
                   "--name", client, previous, "knowitall2", "headless", "init").stdout.strip()
    assert docker("wait", setup).stdout.strip() == "0"
    docker("rm", setup)
    launch(previous)
    wait_for(client, "knowitall2", "headless", "ready")
    inside(server, "python", "-c", server_store + """
assert sorted(row['agent'] for row in accounts.connections(store)) == ['claude-code', 'codex']
Memory(store).remember('Always label fixtures Violetwood.', kind='rule', source='user', scope='global')
""")
    wait_for(client, "python", "-c", local_store + "assert 'Violetwood' in Memory(store).briefing()")
    print("Two registrations and idle pull passed.", flush=True)
    docker("restart", client)
    wait_for(client, "knowitall2", "headless", "ready")
    docker("stop", "-t", "2", server)
    assert inside(client, "knowitall2", "headless", "ready", check=False).returncode
    inside(client, "python", "-c", local_store + """
Memory(store).remember('The offline fixture is Cedarstone.', scope='global')
""")
    docker("stop", client)
    docker("rm", client)
    launch(image)
    inside(client, "python", "-c", local_store + "assert 'Violetwood' in Memory(store).briefing()")
    docker("start", server)
    wait_for(server, "python", "-c", server_store +
             """assert store.connection.execute("SELECT 1 FROM records WHERE text LIKE '%Cedarstone%'").fetchone()
assert len(accounts.connections(store)) == 2""")
    wait_for(client, "knowitall2", "headless", "ready")
    print("Restart, offline recreation without secrets and automatic delivery passed.", flush=True)
    inside(client, "python", "-c", Path(__file__).with_name("probe.py").read_text(encoding="utf-8"))
    print("CLI registrations, stdio MCP and SessionStart passed.", flush=True)
    inside(client, "test", "!", "-f", ".knowitall2/learner/last-start")
    inside(client, "knowitall2", "learn", "--enable")
    wait_for(client, "test", "-f", ".knowitall2/learner/last-start")
    inside(client, "knowitall2", "learn", "--disable")
    print("Opt-in learner wakeup passed.", flush=True)
    # A running session must survive a failed pass. Hide one synthetic key
    # and wait for the worker itself to detect the missing identity.
    docker("exec", "-d", client, "sh", "-c",
           "touch /tmp/started; while ! test -f /tmp/resume; do sleep 1; done; touch /tmp/survived")
    wait_for(client, "test", "-f", "/tmp/started")
    key = ".knowitall2/server/keys/codex.key"
    inside(client, "mv", key, key + ".held")
    for _ in range(15):
        if "Local sync pass failed" in docker("logs", client).stderr:
            break
        time.sleep(1)
    else:
        raise AssertionError("Worker missed absent key")
    assert inside(client, "knowitall2", "headless", "live", check=False).returncode
    inside(client, "mv", key + ".held", key)
    inside(client, "touch", "/tmp/resume")
    wait_for(client, "test", "-f", "/tmp/survived")
    wait_for(client, "knowitall2", "headless", "ready")
    print("Open exec session survived a failed pass.", flush=True)
    inside(client, "sh", "-c", "cp .codex/config.toml saved && echo '[bad' >.codex/config.toml")
    docker("restart", client)
    wait_for(client, "knowitall2", "headless", "live")
    assert inside(client, "knowitall2", "headless", "ready", check=False).returncode
    inside(server, "python", "-c", server_store +
           "Memory(store).remember('The repair fixture is Willowpark.', scope='global')")
    wait_for(client, "python", "-c", local_store +
             """assert store.connection.execute("SELECT 1 FROM records WHERE text LIKE '%Willowpark%'").fetchone()""")
    inside(client, "mv", "saved", ".codex/config.toml")
    wait_for(client, "knowitall2", "headless", "ready")
    docker("stop", client)
    assert docker("inspect", "-f", "{{.State.ExitCode}}", client).stdout.strip() == "0"
    print("Broken config, continued sync, repair and graceful shutdown passed.", flush=True)
    if previous != image:
        docker("rm", client)
        launch(previous)
        wait_for(client, "knowitall2", "headless", "ready")
        inside(client, "python", "-c", local_store + "assert 'Violetwood' in Memory(store).briefing()")
        print("Same-schema rollback passed.", flush=True)


try:
    check()
except Exception:
    print(docker("logs", "--tail", "6", client, check=False).stderr, file=sys.stderr)
    raise
finally:
    docker("rm", "-f", client, server, check=False)
    docker("volume", "rm", home, codes, check=False)
    docker("network", "rm", prefix, check=False)
    for kind, names in (("volume", (home, codes)), ("network", (prefix,)), ("container", (client, server))):
        for name in names:
            if not docker(kind, "inspect", name, check=False).returncode:
                raise RuntimeError(f"Cleanup pending for {name}")
