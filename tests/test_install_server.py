"""Setting up a server with one-click updates (deploy/install_server.py): what it accepts, and what it refuses."""

import base64
import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import _support  # noqa: F401  (keeps the journal out of the real data home)
from test_server_self_update import Gateway

from knowitall2.server import self_update

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
spec = importlib.util.spec_from_file_location("install_server", DEPLOY / "install_server.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


def _pack(point: tuple) -> bytes:
    inverse = pow(point[2], setup._P - 2, setup._P)
    x, y = point[0] * inverse % setup._P, point[1] * inverse % setup._P
    return (y | (x & 1) << 255).to_bytes(32, "little")


def sign(seed: bytes, message: bytes) -> tuple[bytes, bytes]:
    """The public key of ``seed`` and its signature (RFC 8032, 5.1.6)."""

    digest = hashlib.sha512(seed).digest()
    secret = int.from_bytes(digest[:32], "little") & ((1 << 254) - 8) | 1 << 254
    public = _pack(setup._times(secret, setup._BASE))
    nonce = int.from_bytes(hashlib.sha512(digest[32:] + message).digest(), "little") % setup._L
    commitment = _pack(setup._times(nonce, setup._BASE))
    challenge = int.from_bytes(hashlib.sha512(commitment + public + message).digest(), "little") % setup._L
    return public, commitment + ((nonce + challenge * secret) % setup._L).to_bytes(32, "little")


class SignatureTests(unittest.TestCase):
    def test_the_signatures_of_rfc_8032(self) -> None:
        for seed, public, message, signature in (
                ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
                 "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
                 "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
                ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
                 "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
                 "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00")):
            key, data, written = bytes.fromhex(public), bytes.fromhex(message), bytes.fromhex(signature)
            self.assertTrue(setup.signed_by(key, data, written))
            self.assertEqual(sign(bytes.fromhex(seed), data), (key, written))
            for wrong in (written[:-1], bytes([written[0] ^ 1]) + written[1:], written[:40] + bytes([written[40] ^ 1]) + written[41:],
                          written[:32] + (int.from_bytes(written[32:], "little") + setup._L).to_bytes(32, "little"), bytes(64)):
                self.assertFalse(setup.signed_by(key, data, wrong))
            self.assertFalse(setup.signed_by(key, data + b"x", written))
            self.assertFalse(setup.signed_by(bytes([key[0] ^ 1]) + key[1:], data, written))


class ReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway = Gateway(self)
        self.file = b"an image" * 1000
        self.offer()

    def offer(self, *, seed: bytes = bytes(32), **changes) -> None:
        self.gateway.answers["/v1/channels/stable"] = {"schema": 1, "channel": "stable", "version": "1.5.0", "sequence": 4}
        image = {"file": "knowitall2-1.5.0-amd64.tar.gz", "sha256": hashlib.sha256(self.file).hexdigest(),
                 "size": len(self.file), "reference": "knowitall2-server:1.5.0"}
        raw = json.dumps({"schema": 1, "product": "knowitall2", "channel": "stable", "version": "1.5.0", "sequence": 4,
                          "state_layout": 5, "images": {"amd64": image}, **changes}).encode()
        public, signature = sign(seed, raw)
        folder = "/v1/releases/1.5.0"
        self.gateway.answers |= {
            f"{folder}/stable/manifest.json": raw, f"{folder}/files/{image['file']}": self.file,
            f"{folder}/stable/manifest.json.sig": {"key_id": "x", "signature": base64.b64encode(signature).decode()}}
        patch = mock.patch.object(setup, "SIGNERS", (base64.b64encode(sign(bytes(32), b"")[0]).decode(),))
        patch.start()
        self.addCleanup(patch.stop)

    def source(self, key: str = "") -> object:
        return setup.Source(self.gateway.address, key)

    def test_a_signed_release_is_read_and_its_file_checked(self) -> None:
        manifest = setup.newest(self.source("upd1.key"), "stable")
        self.assertEqual(manifest["version"], "1.5.0")
        self.assertEqual({key for _, key in self.gateway.asked}, {"Bearer upd1.key"})
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "image"
            setup.download(self.source(), manifest, manifest["images"]["amd64"], target)
            self.assertEqual(target.read_bytes(), self.file)
            for wrong in (self.file[:-1], self.file + b"x", b"x" + self.file[1:]):
                self.gateway.answers["/v1/releases/1.5.0/files/knowitall2-1.5.0-amd64.tar.gz"] = wrong
                with self.assertRaisesRegex(setup.Stop, "not the one that was signed"):
                    setup.download(self.source(), manifest, manifest["images"]["amd64"], target)

    def test_a_release_that_is_not_properly_signed_is_refused(self) -> None:
        self.offer(seed=b"another key".ljust(32))
        with self.assertRaisesRegex(setup.Stop, "not signed"):
            setup.newest(self.source(), "stable")
        for changes in ({"product": "notes"}, {"channel": "beta"}, {"version": "1.4.0"}, {"schema": 2}):
            self.offer(**changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(setup.Stop, "not the one that was offered"):
                setup.newest(self.source(), "stable")

    def test_an_address_that_does_not_answer_well_is_explained(self) -> None:
        for answer, words in ((404, "offers no such release"), (401, "asks for a key"), (500, "answered 500"), (302, "answered 302"),
                              (b"<html>", "cannot be read"), ({"version": "../1"}, "cannot be read")):
            self.gateway.answers["/v1/channels/stable"] = answer if answer != 404 else None
            with self.subTest(answer=answer), self.assertRaisesRegex(setup.Stop, words):
                setup.newest(self.source(), "stable")
        self.gateway.answers["/v1/channels/stable"] = 403
        with self.assertRaisesRegex(setup.Stop, "did not accept the key"):
            setup.newest(self.source("wrong"), "stable")
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=http.client.BadStatusLine("SSH-2.0")), \
                self.assertRaisesRegex(setup.Stop, "did not answer"):
            setup.newest(self.source(), "stable")

    def test_an_installed_version_is_never_replaced_by_an_older_one(self) -> None:
        for installed, loaded in (("1.6.0", False), ("1.5.0", False), ("1.5.0-rc.2", True), ("1.4.9", True), ("", True)):
            ran = []

            def docker(*arguments: str, **_: object) -> str:
                ran.append(arguments[0])
                return (installed if arguments[-1] == setup.IMAGE else "1.5.0") if arguments[0] == "image" else ""

            with self.subTest(installed=installed), mock.patch.object(setup, "docker", docker), \
                    mock.patch.object(setup.platform, "machine", return_value="x86_64"), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(setup.load(self.source(), "stable"), "1.5.0" if loaded else installed)
                self.assertEqual(("load" in ran, "tag" in ran), (loaded, loaded))


class SetupTests(unittest.TestCase):
    def test_it_takes_the_addresses_the_dashboard_takes(self) -> None:
        for address in ("https://updates.example.com", "https://Updates.example.com:8443/", "https://github.com/Owner/Repo.git",
                        "https://www.github.com/owner/repo/", "http://127.0.0.1:8000", "http://updates.example.com",
                        "https://a.example/path", "https://me@a.example", "https://github.com/owner", "https://github.com/owner/..",
                        "https://github.com/owner/repo/tree/main", "https://a.example:port", "updates.example.com", "https://b\u00fccher.example", "https://a.example\\",
                        "https://a.example|x", "https://a%2eexample.com", "https://a.example,b", "https://[::1]:8443", "http://[::1]:80",
                        "https://update_server.example"):
            with self.subTest(address=address):
                try:
                    found = setup.Source(address)
                except setup.Stop:
                    self.assertIsNone(self_update._origin(address))
                    continue
                self.assertEqual(found.address, self_update._origin(address))
                self.assertEqual(found.channel("stable"), self_update._channel_address(found.address, "stable"))
                self.assertEqual(found.manifest("1.5.0", "stable"), self_update._manifest_address(found.address, "1.5.0", "stable"))
        with self.assertRaisesRegex(setup.Stop, "takes no key"):
            setup.Source("https://github.com/owner/repo", "upd1.key")

    def test_settings_are_changed_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            setup.write_settings(Path(folder), {"KNOWITALL2_PORT": "4200"})
            path.write_text(path.read_text() + "# mine\nKNOWITALL2_RESET_ADMIN=x\n")
            setup.write_settings(Path(folder), {"KNOWITALL2_PORT": "4300", "KNOWITALL2_BIND_ADDRESS": "10.0.0.5"})
            self.assertEqual(path.read_text(), "# mine\nKNOWITALL2_RESET_ADMIN=x\nKNOWITALL2_PORT=4300\nKNOWITALL2_BIND_ADDRESS=10.0.0.5\n")

    def test_another_setup_with_the_same_names_is_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(setup, "check_docker"), \
                mock.patch.object(setup, "load") as load, contextlib.redirect_stderr(io.StringIO()) as said:
            ran = []

            def docker(*arguments: str, **_: object) -> str:
                ran.append(arguments[0])
                if arguments[0] == "ps":
                    return "abc" if arguments[-1] == "name=^/knowitall2-updater$" else ""
                return "/srv/other" if "working_dir" in arguments[-2] else "knowitall2"

            with mock.patch.object(setup, "docker", docker):
                self.assertEqual(setup.main(["--from", "https://updates.example.com", "--folder", folder]), 1)
            self.assertIn("already a container named knowitall2-updater", said.getvalue())
            load.assert_not_called()
            self.assertLessEqual(set(ran), {"ps", "container"})
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_a_project_of_the_same_name_is_only_taken_over_with_the_same_data(self) -> None:
        def docker(*arguments: str, **_: object) -> str:
            if arguments[0] == "ps":
                return "abc" if "label=" in arguments[-1] else ""
            return data if ".Mounts" in arguments[-2] else service

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(setup, "docker", docker):
            data, service = setup.VOLUME, "knowitall2"
            setup.check_place(Path(folder))  # built with deploy/compose.yaml
            for data, service in (("", "knowitall2"), ("their_data", "knowitall2"), (setup.VOLUME, "web")):
                with self.subTest(data=data, service=service), self.assertRaisesRegex(setup.Stop, "would replace it"):
                    setup.check_place(Path(folder))
            data, service = setup.VOLUME, "knowitall2"
            (Path(folder) / "compose.yaml").write_text("services: {}\n")
            with self.assertRaisesRegex(setup.Stop, "belongs to something else"):
                setup.check_place(Path(folder))
            (Path(folder) / "compose.yaml").write_bytes(setup.COMPOSE.read_bytes().replace(b"\r\n", b"\n"))
            setup.check_place(Path(folder))

    def test_the_address_is_set_and_its_key_and_channel_are_kept(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder).as_posix()

            def docker(*arguments: str, data: str, home: str = data) -> str:
                code = arguments[-1].replace("'/data/updates'", repr(home + "/updates"))
                return subprocess.run([sys.executable, "-c", code], input=data, capture_output=True, text=True, check=True).stdout.strip()

            def now() -> tuple:
                settings = json.loads((Path(folder) / "updates/update-settings.json").read_text())
                key = Path(folder) / "updates/update-token"
                return settings["origins"], settings["channel"], key.read_text().strip() if key.exists() else None

            first, second = "https://a.example", "https://b.example"
            with mock.patch.object(setup, "docker", docker):
                self.assertFalse(setup.choose_source(setup.Source(first, "upd1.one"), "beta"))
                self.assertEqual(now(), ([first], "beta", "upd1.one"))
                self.assertFalse(setup.choose_source(setup.Source(first), None))
                self.assertEqual(now(), ([first], "beta", "upd1.one"))
                self.assertFalse(setup.choose_source(setup.Source(second, "upd1.two"), None))
                self.assertEqual(now(), ([second], "beta", "upd1.two"))
                self.assertTrue(setup.choose_source(setup.Source(first), "stable"))
                self.assertEqual(now(), ([first], "stable", None))
                (Path(folder) / "updates/update-settings.json").write_text("[broken")
                self.assertFalse(setup.choose_source(setup.Source(first), None))
                self.assertEqual(now(), ([first], "stable", None))

    def test_nothing_is_changed_while_the_server_is_being_updated(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            updates = Path(folder) / "updates"
            updates.mkdir()

            def docker(*arguments: str) -> str:
                code = arguments[-1].replace("'/data/updates'", repr(updates.as_posix()))
                return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip()

            now = datetime.now(timezone.utc)
            with mock.patch.object(setup, "docker", docker):
                setup.check_quiet()
                for state, at, busy in (("working", now, True), ("installed", now, False), ("working", now - timedelta(hours=2), False)):
                    (updates / "update-status.json").write_text(
                        json.dumps({"state": state, "updated_at": at.isoformat().replace("+00:00", "123Z")}))
                    with self.subTest(state=state, at=at), self.assertRaises(setup.Stop) if busy else contextlib.nullcontext():
                        setup.check_quiet()
                (updates / "update-request.json").write_text("{}")
                with self.assertRaisesRegex(setup.Stop, "being updated"):
                    setup.check_quiet()

    def test_a_key_needs_its_address(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as said, self.assertRaises(SystemExit):
            setup.main(["--ask-key"])
        self.assertIn("add --from", said.getvalue())

    def test_the_compose_file_fits_the_script_and_the_old_setup(self) -> None:
        text = (DEPLOY / "server.compose.yaml").read_text(encoding="utf-8")
        old = (DEPLOY / "compose.yaml").read_text(encoding="utf-8")
        for shared in ("name: knowitall2\n", "\n  knowitall2:\n", "- knowitall2-data:/data"):
            self.assertIn(shared, text)
            self.assertIn(shared, old)
        self.assertEqual(text.count(f"image: {setup.IMAGE}"), 2)
        for name in (setup.SERVER, setup.UPDATER):
            self.assertIn(f"container_name: {name}\n", text)
        for name in setup.SETTINGS.values():
            self.assertIn("${" + name + ":-", text)
        server, updater = text.split("\n  updater:\n")
        self.assertNotIn("docker.sock:", server)
        self.assertNotIn("ports:", updater)


if __name__ == "__main__":
    unittest.main()
