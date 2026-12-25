#!/usr/bin/env python3
"""Set up a KnowItAll2 server that is updated from its own dashboard. Run it on the server's computer.

    sudo python3 deploy/install_server.py --from https://github.com/OWNER/REPOSITORY
    sudo python3 deploy/install_server.py --from https://updates.example.com --ask-key

``--from`` is where the server comes from, and where its updates come from afterwards: a public GitHub repository
that offers the releases, or an update server. The dashboard can change it at any time.

This downloads the newest release, checks that it is signed with a KnowItAll2 release key, and starts it with its
updater beside it. A server that was built with deploy/compose.yaml keeps its data. Run again, it only applies the
settings given: new versions are installed from the dashboard, and an older one is never put back.

Needs Docker with Compose, and Python 3.8 or newer. Nothing else is installed.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

PRODUCT = "knowitall2"
# The public halves of the keys that sign releases. A release signed by neither is not installed.
SIGNERS = (
    "rMTQZXZE82fWKmwDfjRAsYL7ukIGG/c2Dz2sUg4pmF4=",
    "P3IBGWrRxJPJmjOjZGfyDrrveEQGRenaSbBxyPmXZ4s=",
)
IMAGE = "knowitall2-server:installed"
SERVER, UPDATER, PROJECT = "knowitall2-server", "knowitall2-updater", "knowitall2"
VOLUME = "knowitall2_knowitall2-data"
COMPOSE = Path(__file__).resolve().with_name("server.compose.yaml")
SETTINGS = {"bind": "KNOWITALL2_BIND_ADDRESS", "port": "KNOWITALL2_PORT", "trusted_proxy": "KNOWITALL2_TRUSTED_PROXY"}
VERSION = re.compile(r"\d{1,6}\.\d{1,6}\.\d{1,6}(-rc\.\d{1,6})?")
HOST = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9._-]*|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?")
GITHUB = re.compile(r"/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?")


class Stop(Exception):
    """Why the setup cannot go on, in words for the person running it."""


# Ed25519 signatures (RFC 8032), checked here because Python has nothing for it and nothing may be installed first.

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_ROOT = pow(2, (_P - 1) // 4, _P)


def _add(a: tuple, b: tuple) -> tuple:
    x = (a[1] - a[0]) * (b[1] - b[0]) % _P
    y = (a[1] + a[0]) * (b[1] + b[0]) % _P
    t = 2 * a[3] * b[3] * _D % _P
    z = 2 * a[2] * b[2] % _P
    e, f, g, h = y - x, z - t, z + t, y + x
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _times(number: int, point: tuple) -> tuple:
    result = (0, 1, 1, 0)
    while number:
        if number & 1:
            result = _add(result, point)
        point = _add(point, point)
        number >>= 1
    return result


def _point(data: bytes) -> tuple | None:
    y = int.from_bytes(data, "little")
    sign, y = y >> 255, y & (1 << 255) - 1
    if y >= _P:
        return None
    square = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(square, (_P + 3) // 8, _P)
    if (x * x - square) % _P:
        x = x * _ROOT % _P
    if (x * x - square) % _P or not x and sign:
        return None
    if x & 1 != sign:
        x = _P - x
    return x, y, 1, x * y % _P


_BASE = _point((4 * pow(5, _P - 2, _P) % _P).to_bytes(32, "little"))


def signed_by(key: bytes, message: bytes, signature: bytes) -> bool:
    if len(key) != 32 or len(signature) != 64:
        return False
    public, commitment = _point(key), _point(signature[:32])
    number = int.from_bytes(signature[32:], "little")
    if public is None or commitment is None or number >= _L:
        return False
    digest = int.from_bytes(hashlib.sha512(signature[:32] + key + message).digest(), "little") % _L
    left, right = _times(number, _BASE), _add(commitment, _times(digest, public))
    return not ((left[0] * right[2] - right[0] * left[2]) % _P or (left[1] * right[2] - right[1] * left[2]) % _P)


# Reading a release

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Source:
    """Where a release is read from: an update server, or a public GitHub repository (which never gets the key)."""

    def __init__(self, address: str, key: str = "") -> None:
        try:
            parts = urlsplit(address.strip())
            host, port = parts.hostname, parts.port
        except ValueError:
            host = None
        local = host in ("127.0.0.1", "::1") and parts.scheme == "http"
        if not host or not (parts.scheme == "https" or local) or "@" in parts.netloc or parts.query or parts.fragment \
                or not HOST.fullmatch(parts.netloc) or re.search(r"[\s,]", address.strip()):
            raise Stop(f"{address} is not an address like https://updates.example.com or https://github.com/owner/repository")
        self.key = key
        self.github = host in ("github.com", "www.github.com")
        if self.github:
            path = GITHUB.fullmatch(parts.path)
            if not path or port is not None or not path[2].strip("."):
                raise Stop(f"{address} does not name a GitHub repository, like https://github.com/owner/repository")
            self.path = f"{path[1]}/{path[2]}".lower()
            self.address = f"https://github.com/{self.path}"
            if key:
                raise Stop("GitHub takes no key; leave it out")
        elif parts.path.strip("/"):
            raise Stop(f"{address} has more than a name in it; an update server's address is like https://updates.example.com")
        else:
            self.address = f"{parts.scheme}://{parts.netloc.lower()}"

    def channel(self, channel: str) -> str:
        if self.github:
            return f"https://raw.githubusercontent.com/{self.path}/app-updates/updates/channels/{channel}.json"
        return f"{self.address}/v1/channels/{channel}"

    def manifest(self, version: str, channel: str) -> str:
        if self.github:
            return (f"https://raw.githubusercontent.com/{self.path}/app-updates/updates/releases/"
                    f"{version}/{channel}/manifest.json")
        return f"{self.address}/v1/releases/{version}/{channel}/manifest.json"

    def file(self, version: str, name: str) -> str:
        if self.github:
            return f"https://github.com/{self.path}/releases/download/v{version}/{name}"
        return f"{self.address}/v1/releases/{version}/files/{name}"

    def open(self, address: str):
        request = urllib.request.Request(address, headers={"User-Agent": f"{PRODUCT}-setup/1"})
        # Only GitHub sends its downloads elsewhere. An update server that does must not take the key along.
        opener = urllib.request.build_opener() if self.github else urllib.request.build_opener(_NoRedirect)
        if self.key:
            request.add_header("Authorization", f"Bearer {self.key}")
        try:
            return opener.open(request, timeout=60)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and not self.github:
                raise Stop(f"{self.address} did not accept the key" if self.key
                           else f"{self.address} asks for a key: add --ask-key") from None
            if exc.code == 404:
                raise Stop(f"{self.address} offers no such release ({address})") from None
            raise Stop(f"{self.address} answered {exc.code}") from None
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise Stop(f"{self.address} did not answer: {getattr(exc, 'reason', None) or exc}") from None

    def read(self, address: str, limit: int) -> bytes:
        with self.open(address) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise Stop(f"the answer of {self.address} is too large")
        return data


def newest(source: Source, channel: str) -> dict:
    """The channel's release, once its signature is checked."""

    try:
        pointer = json.loads(source.read(source.channel(channel), 16 * 1024))
        version = pointer["version"]
        if not VERSION.fullmatch(version):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise Stop(f"the answer of {source.address} cannot be read; is it an update address?") from None
    address = source.manifest(version, channel)
    raw, signature = source.read(address, 256 * 1024), source.read(address + ".sig", 16 * 1024)
    try:
        written = base64.b64decode(json.loads(signature)["signature"], validate=True)
    except (ValueError, KeyError, TypeError):
        raise Stop("the release's signature cannot be read") from None
    if not any(signed_by(base64.b64decode(key), raw, written) for key in SIGNERS):
        raise Stop("the release is not signed with a KnowItAll2 release key, so it was not installed")
    manifest = json.loads(raw)
    if [manifest.get(key) for key in ("schema", "product", "channel", "version")] != [1, PRODUCT, channel, version]:
        raise Stop("the signed release is not the one that was offered")
    return manifest


def download(source: Source, manifest: dict, image: dict, target: Path) -> None:
    digest, size = hashlib.sha256(), 0
    with source.open(source.file(manifest["version"], image["file"])) as response, open(target, "wb") as stream:
        while size <= image["size"]:
            block = response.read(1 << 20)
            if not block:
                break
            stream.write(block)
            digest.update(block)
            size += len(block)
    if size != image["size"] or digest.hexdigest() != image["sha256"]:
        raise Stop("the downloaded file is not the one that was signed; try again")


# Docker

def docker(*arguments: str, data: str | None = None, check: bool = True) -> str:
    done = subprocess.run(["docker", *arguments], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if check and done.returncode:
        raise Stop(f"docker {arguments[0]} failed: {done.stderr.strip()[-800:]}")
    return done.stdout.strip() if not done.returncode else ""


def label(container: str, name: str) -> str:
    return docker("container", "inspect", "--format", f'{{{{index .Config.Labels "{name}"}}}}', container, check=False)


def check_docker() -> None:
    if shutil.which("docker") is None:
        raise Stop("Docker is not installed here. Install Docker first: https://docs.docker.com/engine/install/")
    docker("version", "--format", "{{.Server.Version}}")
    docker("compose", "version")
    if not Path("/var/run/docker.sock").exists():
        raise Stop("the updater needs Docker's socket at /var/run/docker.sock, which is not here")


def check_place(folder: Path) -> None:
    """Refuse to take over the containers or the folder of another setup that happens to have the same names."""

    for container in (SERVER, UPDATER):
        if not docker("ps", "-aq", "--filter", f"name=^/{container}$"):
            continue
        owner = label(container, "com.docker.compose.project.working_dir")
        if label(container, "com.docker.compose.project") != PROJECT or not owner or Path(owner).resolve() != folder:
            raise Stop(f"there is already a container named {container}, set up in {owner or 'another way'}; "
                       f"use --folder with that folder, or leave that server as it is")
    for container in docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={PROJECT}").split():
        # Compose would replace these. Only a server on the same data volume is this one, set up now or the old way.
        data = docker("container", "inspect", "--format",
                      '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}', container)
        if label(container, "com.docker.compose.service") not in ("knowitall2", "updater") or data != VOLUME:
            raise Stop(f"another setup here is also named {PROJECT} (container {container}); this one would replace it. "
                       f"Nothing was changed")
    compose = folder / "compose.yaml"
    if compose.exists() and f"container_name: {SERVER}\n" not in compose.read_text(encoding="utf-8", errors="replace"):
        raise Stop(f"{compose} belongs to something else; name another folder with --folder")


def check_quiet() -> None:
    """Refuse to touch the containers while the updater replaces one: it would take that for a failed update."""

    code = """import datetime, json, pathlib
folder = pathlib.Path('/data/updates')
try:
    status = json.loads((folder / 'update-status.json').read_text(encoding='utf-8'))
    since = datetime.datetime.fromisoformat(status['updated_at'][:19] + '+00:00')
    working = status['state'] == 'working' and datetime.datetime.now(datetime.timezone.utc) - since < datetime.timedelta(hours=1)
except (OSError, ValueError, KeyError, TypeError):
    working = False
print('busy' if working or (folder / 'update-request.json').exists() else 'quiet')
"""
    if docker("run", "--rm", "--volumes-from", SERVER, "--entrypoint", "python", IMAGE, "-c", code) == "busy":
        raise Stop("the server is being updated; try again when its dashboard says that it is done")


def data_layout(image: str) -> int:
    """The layout of the data an earlier server left here, or 0."""

    if not docker("volume", "ls", "-q", "--filter", f"name=^{VOLUME}$"):
        return 0
    code = ("import pathlib, sqlite3\np = pathlib.Path('/data/knowitall2.db')\n"
            "print(sqlite3.connect(p).execute(\"select value from meta where key = 'schema_version'\").fetchone()[0]"
            " if p.exists() else 0)")
    return int(docker("run", "--rm", "-v", f"{VOLUME}:/data", "--entrypoint", "python", image, "-c", code))


def order(version: str) -> tuple:
    """A version as something to compare: a release candidate comes before its release."""

    numbers, _, candidate = version.partition("-rc.")
    return (*map(int, numbers.split(".")), not candidate, int(candidate or 0))


def version_of(image: str) -> str:
    """The version an image here says it is, or "" when there is no such image."""

    found = docker("image", "inspect", "--format", '{{index .Config.Labels "org.opencontainers.image.version"}}', image, check=False)
    return found if VERSION.fullmatch(found) else ""


def load(source: Source, channel: str) -> str:
    """Make the newest release the installed one, unless the one from an earlier setup is as new; its version."""

    machine = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower(), "")
    manifest = newest(source, channel)
    version, image = manifest["version"], manifest["images"].get(machine)
    if image is None:
        raise Stop(f"version {version} is not made for this kind of computer ({platform.machine()})")
    installed = version_of(IMAGE)
    if installed and order(installed) >= order(version):
        if installed == version and data_layout(IMAGE) > manifest["state_layout"]:
            raise Stop(f"the data here was written by a newer version than {version}; nothing was changed")
        return installed
    print(f"Downloading version {version} ({image['size'] / 1e6:.0f} MB) from {source.address} ...", flush=True)
    with tempfile.TemporaryDirectory(prefix="knowitall2-setup-") as folder:
        archive = Path(folder) / "image.tar.gz"
        download(source, manifest, image, archive)
        docker("load", "--input", str(archive))
    found = version_of(image["reference"])
    if found != version:
        raise Stop(f"the image says it is version {found or '?'}, not {version}")
    there = data_layout(image["reference"])
    if there > manifest["state_layout"]:
        raise Stop(f"the data here was written by a newer version than {version}; nothing was changed")
    docker("tag", image["reference"], IMAGE)
    return version


# The server's folder

def write_settings(folder: Path, given: dict[str, str]) -> None:
    """Put the settings given into .env and keep every other line."""

    path = folder / ".env"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for name, value in given.items():
        lines = [line for line in lines if line.split("=", 1)[0].strip() != name] + [f"{name}={value}"]
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")


def choose_source(source: Source, channel: str | None) -> bool:
    """Have the server's updates come from the same address, as if it had been chosen on the dashboard.

    A key that is there stays while the address does; whether one for another address was forgotten."""

    code = """import json, os, pathlib, sys
given = json.load(sys.stdin)
folder = pathlib.Path('/data/updates')
folder.mkdir(exist_ok=True)
def put(name, text):
    part = folder / (name + '.setup')
    part.write_text(text, encoding='utf-8')
    part.chmod(0o600)
    os.replace(part, folder / name)
try:
    before = json.loads((folder / 'update-settings.json').read_text(encoding='utf-8'))
except (OSError, ValueError):
    before = {}
before = before if isinstance(before, dict) else {}
channel = given['channel'] or (before.get('channel') if before.get('channel') in ('stable', 'beta') else 'stable')
token = folder / 'update-token'
if given['key'] or before.get('origins') != [given['address']]:
    if token.exists() and not given['key']:
        print('forgotten')
    token.unlink(missing_ok=True)
put('update-settings.json', json.dumps({'schema': 1, 'channel': channel, 'origins': [given['address']]}) + '\\n')
if given['key']:
    put('update-token', given['key'] + '\\n')
"""
    said = docker("run", "--rm", "-i", "--volumes-from", SERVER, "--entrypoint", "python", IMAGE, "-c", code,
           data=json.dumps({"address": source.address, "channel": channel, "key": source.key}))
    return said == "forgotten"


def wait_until_healthy(seconds: int = 180) -> None:
    for _ in range(seconds):
        state = docker("container", "inspect", "--format", "{{.State.Status}} {{.State.Health.Status}}", SERVER, check=False)
        if state == "running healthy":
            return
        time.sleep(1)
    raise Stop(f"the server did not start in time; see: docker logs {SERVER}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from", dest="address", help="where the server and its updates come from")
    parser.add_argument("--ask-key", action="store_true", help="ask for the key the update server wants")
    parser.add_argument("--key-file", type=Path, help="a file holding that key")
    parser.add_argument("--channel", choices=("stable", "beta"), help=argparse.SUPPRESS)
    parser.add_argument("--folder", type=Path, default=Path("/opt/knowitall2"), help="the server's folder (default: %(default)s)")
    parser.add_argument("--bind", help="the address of this computer to listen on (default: only this computer itself)")
    parser.add_argument("--port", type=int, help="the port to listen on (default: 4191)")
    parser.add_argument("--trusted-proxy", help="the address or network of the reverse proxy in front of it")
    arguments = parser.parse_args(argv)
    if (arguments.ask_key or arguments.key_file) and not arguments.address:
        parser.error("a key goes with an address: add --from")
    folder = arguments.folder.resolve()
    try:
        key = ""
        if arguments.key_file:
            key = arguments.key_file.read_text(encoding="utf-8").strip()
        elif arguments.ask_key:
            key = getpass.getpass("Key (it is not shown): ").strip()
        if (arguments.ask_key or arguments.key_file) and not re.fullmatch(r"[!-~]{1,2048}", key):
            raise Stop("that is not a key: it is one line of letters, digits and signs")
        source = Source(arguments.address, key) if arguments.address else None
        check_docker()
        check_place(folder)
        there = bool(docker("ps", "-aq", "--filter", f"name=^/{SERVER}$"))
        if not there:
            version = load(source, arguments.channel or "stable") if source else version_of(IMAGE)
            if not version:
                parser.error("--from is needed: the address the server comes from")
        else:
            check_quiet()
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(COMPOSE, folder / "compose.yaml.new")  # whole or not at all, also when the disk is full
        os.replace(folder / "compose.yaml.new", folder / "compose.yaml")
        write_settings(folder, {name: str(getattr(arguments, option)) for option, name in SETTINGS.items()
                                if getattr(arguments, option) is not None})
        compose = ("compose", "--project-directory", str(folder), "--file", str(folder / "compose.yaml"))
        docker(*compose, "up", "--no-start")
        if source is not None and choose_source(source, arguments.channel):
            print("The key saved for the earlier address was forgotten.")
        if source is not None and there:
            docker("restart", SERVER)  # so that it looks at the new address now, not in a few hours
        docker(*compose, "up", "--detach")
        wait_until_healthy()
    except (Stop, OSError, http.client.HTTPException) as exc:
        print(f"Setup stopped: {exc}", file=sys.stderr)
        return 1
    address = docker("port", SERVER, "8080/tcp").splitlines()[0]
    if there:
        print(f"The server was already set up in {folder}; the settings were applied. New versions are installed from its dashboard.")
    else:
        print(f"KnowItAll2 {version} is running. Its folder is {folder}; its settings are in {folder / '.env'}.")
    print(f"Open http://{address}/")
    code = [line for line in docker("logs", "--tail", "50", SERVER).splitlines() if "setup code" in line]
    if code:
        print(code[-1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
