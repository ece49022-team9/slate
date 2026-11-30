"""Drive scripts/provision.py and the demo's Wi-Fi join against a fake board that
answers the way firmware/main/cloud.cpp does."""

import asyncio
import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID
from slate.browser import board as bridge
from slate.link import Link

from scripts import provision

URL = "https://slate.example"
TOKEN = "device-token"
CLOUD_LINE = "cloud wss://slate.example/api/device/socket device-token"


class FakeBoard:
    def __init__(self, join: str = "up", ca: str = "ok", cloud: bool = True):
        self.join = join
        self.ca = ca
        self.cloud = cloud
        self.lines: list[str] = []
        self.pending = bytearray()
        self.staged = 0
        directory = tempfile.TemporaryDirectory(prefix="slate-provision-")
        self.directory = directory
        self.link = Link(self.receive, Path(directory.name) / "serial.log")

    def say(self, *lines: str) -> None:
        loop = asyncio.get_running_loop()
        for line in lines:
            loop.call_soon(self.link.feed, (line + "\n").encode())

    def receive(self, data: bytes) -> None:
        self.pending += data
        while b"\n" in self.pending:
            raw, _, rest = bytes(self.pending).partition(b"\n")
            self.pending = bytearray(rest)
            line = raw.decode().removeprefix("!")
            self.lines.append(line)
            self.answer(line)

    def answer(self, line: str) -> None:
        if line == "net ca clear":
            self.staged = 0
            self.say("slate.net: ca cleared")
        elif line.startswith("net ca add "):
            if self.ca != "ok":
                self.say(f"slate.net: invalid ca line: {self.ca}")
                return
            self.staged += len(line) - len("net ca add ") + 1
            self.say(f"slate.net: ca staged {self.staged} bytes")
        elif line.startswith("net wifi "):
            if self.join == "up":
                self.say(
                    "slate.net: joining eduroam",
                    "slate.net: down",
                    "slate.net: up 10.186.4.7 rssi=-61 dBm ssid=eduroam",
                    "slate.net: saved eduroam",
                )
            elif self.join == "unsaved":
                self.say(
                    "slate.net: up 10.186.4.7 rssi=-61 dBm ssid=eduroam",
                    "slate.net: provisioning save failed wifi",
                )
            elif self.join == "rejected":
                self.say("slate.net: invalid wifi provisioning: identity empty")
            elif self.join == "fails":
                self.say(
                    "slate.net: joining eduroam",
                    "slate.net: down reason=23",
                    "slate.net: could not join eduroam; kept the previous network",
                )
        elif line.startswith("cloud ") and self.cloud:
            self.say("slate.cloud: provisioned", "slate.cloud: connected")

    def close(self) -> None:
        self.link.close()
        self.directory.cleanup()


def root_pem() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Campus Root")])
    now = datetime.datetime.now(datetime.UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
        .public_bytes(Encoding.PEM)
    )


class ProvisionScriptTests(unittest.IsolatedAsyncioTestCase):
    async def run_provision(self, fake: FakeBoard, argv: list[str]) -> None:
        args, command, ca = provision.arguments(["/dev/cu.fake", *argv])
        reader = asyncio.create_task(asyncio.sleep(3600))

        async def open_board(port, log):
            self.assertEqual(port, "/dev/cu.fake")
            return fake.link, reader

        with (
            mock.patch.object(provision, "open_board", open_board),
            mock.patch.object(provision, "cloud", lambda: (URL, TOKEN)),
        ):
            await provision.provision(args.port, command, ca, args.identity is not None)
        self.assertTrue(reader.cancelled())

    async def test_personal_network_sends_the_same_two_lines_as_before(self):
        fake = FakeBoard()
        self.addCleanup(fake.close)
        await self.run_provision(fake, ["--ssid", "Home", "--password", "secret"])
        self.assertEqual(fake.lines, ['net wifi "Home" "secret"', CLOUD_LINE])

    async def test_eduroam_sends_identity_and_anonymous_identity(self):
        fake = FakeBoard()
        self.addCleanup(fake.close)
        await self.run_provision(
            fake,
            [
                "--ssid",
                "eduroam",
                "--password",
                "career password",
                "--identity",
                "pete@purdue.edu",
                "--anonymous-identity",
                "anonymous@purdue.edu",
            ],
        )
        self.assertEqual(
            fake.lines,
            [
                'net wifi "eduroam" "career password" "pete@purdue.edu" '
                '"anonymous@purdue.edu"',
                CLOUD_LINE,
            ],
        )

    async def test_ca_certificate_is_staged_line_by_line_before_the_join(self):
        fake = FakeBoard()
        self.addCleanup(fake.close)
        pem = root_pem()
        with tempfile.NamedTemporaryFile(suffix=".pem") as file:
            file.write(pem)
            file.flush()
            await self.run_provision(
                fake,
                [
                    "--ssid",
                    "eduroam",
                    "--password",
                    "pw",
                    "--identity",
                    "pete@purdue.edu",
                    "--ca-cert",
                    file.name,
                    "--server-domain",
                    "radius.purdue.edu",
                ],
            )
        body = [line.removeprefix("net ca add ") for line in fake.lines[1:-2]]
        self.assertEqual(fake.lines[0], "net ca clear")
        self.assertEqual(body[0], "-----BEGIN CERTIFICATE-----")
        self.assertEqual(body[-1], "-----END CERTIFICATE-----")
        self.assertEqual(
            x509.load_pem_x509_certificate(("\n".join(body) + "\n").encode()),
            x509.load_pem_x509_certificate(pem),
        )
        self.assertEqual(
            fake.lines[-2],
            'net wifi "eduroam" "pw" "pete@purdue.edu" "" "radius.purdue.edu"',
        )
        self.assertEqual(fake.lines[-1], CLOUD_LINE)

    async def test_failed_join_stops_before_the_cloud_and_says_why(self):
        for join, said in (
            ("fails", "could not join eduroam"),
            ("rejected", "invalid wifi provisioning: identity empty"),
            ("unsaved", "provisioning save failed wifi"),
        ):
            with self.subTest(join=join):
                fake = FakeBoard(join=join)
                self.addCleanup(fake.close)
                with self.assertRaises(RuntimeError) as caught:
                    await self.run_provision(
                        fake,
                        ["--ssid", "eduroam", "--password", "pw", "--identity", "x@y"],
                    )
                self.assertIn(said, str(caught.exception))
                self.assertNotIn("pw", str(caught.exception).replace("provision", ""))
                self.assertFalse(any(line.startswith("cloud ") for line in fake.lines))

    async def test_a_refused_ca_line_stops_before_the_join(self):
        fake = FakeBoard(ca="line over 76 bytes")
        self.addCleanup(fake.close)
        with tempfile.NamedTemporaryFile(suffix=".pem") as file:
            file.write(root_pem())
            file.flush()
            with self.assertRaises(RuntimeError) as caught:
                await self.run_provision(
                    fake,
                    [
                        "--ssid",
                        "eduroam",
                        "--password",
                        "pw",
                        "--identity",
                        "x@y",
                        "--ca-cert",
                        file.name,
                    ],
                )
        self.assertIn("invalid ca line", str(caught.exception))
        self.assertFalse(any(line.startswith("net wifi") for line in fake.lines))

    async def test_a_silent_board_times_out_with_a_clear_message(self):
        fake = FakeBoard(join="silent")
        self.addCleanup(fake.close)
        with (
            mock.patch.object(provision, "JOIN_SECONDS", 0.2),
            self.assertRaises(RuntimeError) as caught,
        ):
            await self.run_provision(fake, ["--ssid", "Home", "--password", "pw"])
        self.assertIn(
            "did not say 'slate.net: saved' within 0.2 s", str(caught.exception)
        )


class ProvisionArgumentTests(unittest.TestCase):
    def test_enterprise_password_is_asked_for_when_not_given(self):
        with mock.patch.object(
            provision.getpass, "getpass", return_value="typed pw"
        ) as asked:
            args, command, ca = provision.arguments(
                [
                    "/dev/x",
                    "--ssid",
                    "eduroam",
                    "--password",
                    "",
                    "--identity",
                    "p@purdue.edu",
                ]
            )
        asked.assert_called_once()
        self.assertNotIn("typed pw", asked.call_args.args[0])
        self.assertEqual(command, 'net wifi "eduroam" "typed pw" "p@purdue.edu"')
        self.assertEqual(ca, [])

    def test_flags_that_need_an_identity_or_a_ca_are_refused(self):
        for argv in (
            ["--password", "pw", "--anonymous-identity", "anonymous@purdue.edu"],
            ["--password", "pw", "--ca-cert", "/tmp/none.pem"],
            ["--password", "pw", "--server-domain", "radius.purdue.edu"],
            ["--password", "pw", "--identity", "p@x", "--server-domain", "r.x"],
            ["--password", "pw", "--identity", "p@x", "--ca-cert", "/nonexistent.pem"],
            ["--password", "p" * 65],
        ):
            with (
                self.subTest(argv=argv),
                mock.patch("sys.stderr"),
                self.assertRaises(SystemExit),
            ):
                provision.arguments(["/dev/x", "--ssid", "eduroam", *argv])


class DemoWifiJoinTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="slate-demo-")
        self.addCleanup(self.directory.cleanup)
        self.board = bridge.BoardBridge(log=Path(self.directory.name) / "demo.log")

    def attach(self, fake: FakeBoard) -> None:
        self.addCleanup(fake.close)
        self.board.attach(fake.link, "/dev/cu.fake")

    async def finish(self) -> None:
        task = self.board._setup_task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    async def test_demo_joins_eduroam_with_a_username(self):
        fake = FakeBoard()
        self.attach(fake)
        with mock.patch.object(bridge, "cloud", lambda: (URL, TOKEN)):
            self.board.join_wifi("eduroam", "pw", "pete@purdue.edu", "")
            await self.finish()
        self.assertEqual(
            [line for line in fake.lines if not line.startswith("@")],
            ["net ca clear", 'net wifi "eduroam" "pw" "pete@purdue.edu"', CLOUD_LINE],
        )
        self.assertEqual(self.board.setup["stage"], "done")

    async def test_demo_names_a_wrong_username_or_password(self):
        fake = FakeBoard(join="fails")
        self.attach(fake)
        with mock.patch.object(bridge, "cloud", lambda: (URL, TOKEN)):
            self.board.join_wifi("eduroam", "pw", "pete@purdue.edu", "")
            await self.finish()
        self.assertEqual(self.board.setup["stage"], "failed")
        self.assertIn("Wrong username or password", self.board.setup["message"])

    async def test_demo_refuses_an_anonymous_identity_without_a_username(self):
        self.attach(FakeBoard())
        with self.assertRaises(ValueError):
            self.board.join_wifi("eduroam", "pw", "", "anonymous@purdue.edu")


if __name__ == "__main__":
    unittest.main()
