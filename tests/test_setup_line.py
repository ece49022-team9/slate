"""Run firmware/main/setup_line.cpp on the host against slate.setup_protocol and the
shared vectors in tests/vectors/setup_protocol.json."""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from slate import setup_protocol as protocol

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE = ROOT / "firmware/main"
HARNESS = ROOT / "tests/firmware_host/setup_line_harness.cpp"
VECTORS = json.loads((ROOT / "tests/vectors/setup_protocol.json").read_text())
SECURITY = st.sampled_from(protocol.SECURITIES)
SSID = st.binary(max_size=34)
SECRET = st.binary(min_size=6, max_size=60).filter(lambda b: b"\0" not in b)


class Device:
    def __init__(self, binary: Path):
        self.process = subprocess.Popen(
            [str(binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )

    def ask(self, *parts: str) -> list[str]:
        self.process.stdin.write((" ".join(parts) + "\n").encode())
        self.process.stdin.flush()
        reply = self.process.stdout.readline().decode().rstrip("\n").split("\t")
        if reply[0] not in ("ok", "error"):
            raise AssertionError(f"unexpected harness reply {reply!r}")
        return reply

    def encode(self, data: bytes) -> str:
        return self.ask("encode", data.hex())[1]

    def decode(self, text: str) -> bytes | None:
        kind, value = self.ask("decode", text.encode().hex())
        return bytes.fromhex(value) if kind == "ok" else None

    def scan(self, networks: list[protocol.Network]) -> list[str]:
        entries = ";".join(
            f"{n.ssid.hex()},{n.rssi},{protocol.SECURITIES.index(n.security)},{n.channel}"
            for n in networks
        )
        return self.ask("scan", entries)[1:]

    def join(self, arguments: str | bytes) -> dict | str:
        data = arguments.encode() if isinstance(arguments, str) else arguments
        kind, *rest = self.ask("join", data.hex())
        if kind == "error":
            return rest[0]
        names = ("ssid", "password", "identity", "anonymous", "domain")
        return {
            name: None if value == "-" else bytes.fromhex(value[1:])
            for name, value in zip(names, rest, strict=True)
        }

    def watch(self, seen: bool, rssi: int, events: list) -> tuple[str, int, str]:
        _, reason, at, text = self.ask(
            "watch", str(int(seen)), str(rssi), *(str(event) for event in events)
        )
        return reason, int(at), text

    def hello(self, name, mac, linked, up, ssid) -> tuple[str, str]:
        reply = self.ask(
            "hello", name, mac.hex(), str(int(linked)), str(int(up)), ssid.hex()
        )
        return reply[1], reply[2]

    def link(self, origin: str, allow_http: bool) -> str:
        kind, value = self.ask("link", str(int(allow_http)), origin.encode().hex())
        if kind == "error":
            raise ValueError(value)
        return value

    def show(self, ssid: bytes) -> str:
        return bytes.fromhex(self.ask("show", ssid.hex())[1]).decode()

    def feed(self, data: bytes) -> list[tuple[str, bytes]]:
        events = []
        for entry in self.ask("feed", data.hex())[1:]:
            kind, _, value = entry.partition(":")
            events.append((kind, bytes.fromhex(value)))
        return events

    def close(self) -> None:
        self.process.stdin.close()
        self.process.wait(10)


def networks():
    return st.lists(
        st.builds(
            protocol.Network,
            SSID,
            st.integers(-100, -20),
            SECURITY,
            st.integers(1, 14),
        ),
        max_size=40,
    )


@unittest.skipUnless(shutil.which("g++"), "host C++ compiler unavailable")
class SetupLineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="slate-setup-")
        cls.addClassCleanup(cls.directory.cleanup)
        binary = Path(cls.directory.name) / "setup_line"
        subprocess.run(
            [
                "g++",
                "-std=c++17",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-fsanitize=address,undefined",
                "-fno-sanitize-recover=all",
                f"-I{FIRMWARE}",
                str(HARNESS),
                str(FIRMWARE / "setup_line.cpp"),
                str(FIRMWARE / "wifi_login.cpp"),
                "-o",
                str(binary),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        cls.device = Device(binary)
        cls.addClassCleanup(cls.device.close)

    def setUp(self):
        self.device.feed(b"\n")

    def test_vectors_base64url(self):
        for case in VECTORS["base64url"]:
            data = bytes.fromhex(case["bytes"])
            self.assertEqual(self.device.encode(data), case["text"])
            self.assertEqual(protocol.encode(data), case["text"])
            self.assertEqual(self.device.decode(case["text"]), data)
        for text in VECTORS["base64url_invalid"]:
            with self.subTest(text=text):
                self.assertIsNone(self.device.decode(text))
                self.assertIsNone(protocol.decode(text))

    def test_vectors_scan(self):
        for case in VECTORS["scan"]:
            found = [
                protocol.Network(
                    bytes.fromhex(n["ssid"]), n["rssi"], n["security"], n["channel"]
                )
                for n in case["networks"]
            ]
            self.assertEqual(self.device.scan(found), case["lines"])
            self.assertEqual([n.line() for n in protocol.select(found)], case["lines"])

    def test_vectors_join(self):
        for case in VECTORS["join"]:
            fields = [bytes.fromhex(f) for f in case["fields"]]
            self.assertEqual(protocol.join_line(*fields), case["line"])
            parsed = {
                k: None if v is None else bytes.fromhex(v)
                for k, v in case["parsed"].items()
            }
            self.assertEqual(self.device.join(case["line"][5:]), parsed)
        for case in VECTORS["join_invalid"]:
            with self.subTest(arguments=case["arguments"]):
                self.assertEqual(self.device.join(case["arguments"]), case["error"])
                self.assertEqual(protocol.parse_join(case["arguments"]), case["error"])

    def test_vectors_join_reasons(self):
        for case in VECTORS["join_reasons"]:
            with self.subTest(case=case):
                expected = (case["reason"], case["at"], case["screen"])
                self.assertEqual(
                    self.device.watch(case["seen"], case["rssi"], case["events"]),
                    expected,
                )
                self.assertEqual(
                    protocol.watch(case["seen"], case["rssi"], case["events"]),
                    expected[:2],
                )

    def test_vectors_hello_link_and_screen(self):
        for case in VECTORS["hello"]:
            args = (
                case["name"],
                bytes.fromhex(case["mac"]),
                case["linked"],
                case["up"],
                bytes.fromhex(case["ssid"]),
            )
            self.assertEqual(
                self.device.hello(*args), (case["line"], case["hardware_id"])
            )
            self.assertEqual(protocol.hello(*args), case["line"])
        for case in VECTORS["link"]:
            with self.subTest(origin=case["origin"]):
                for link in (self.device.link, protocol.link_url):
                    if "url" in case:
                        self.assertEqual(
                            link(case["origin"], case["allow_http"]), case["url"]
                        )
                    else:
                        with self.assertRaisesRegex(ValueError, case["error"]):
                            link(case["origin"], case["allow_http"])
        for case in VECTORS["display_name"]:
            ssid = bytes.fromhex(case["ssid"])
            self.assertEqual(self.device.show(ssid), case["shown"])
            self.assertEqual(protocol.display_name(ssid), case["shown"])

    def test_vectors_line_stream_and_replies(self):
        model = protocol.LineStream()
        for chunk, expected in zip(
            VECTORS["line_stream"]["chunks"],
            VECTORS["line_stream"]["events"],
            strict=True,
        ):
            data = bytes.fromhex(chunk)
            events = [[kind, value.hex()] for kind, value in self.device.feed(data)]
            self.assertEqual(events, expected)
            self.assertEqual(
                [[kind, value.hex()] for kind, value in model.feed(data)], expected
            )
        self.device.feed(b"\n")
        for case in VECTORS["replies"]:
            self.assertEqual(protocol.parse_reply(case["line"]), case["parsed"])

    @settings(max_examples=500, deadline=None)
    @given(st.binary(max_size=80))
    def test_base64url_round_trips_any_bytes(self, data):
        text = self.device.encode(data)
        self.assertEqual(text, protocol.encode(data))
        self.assertNotIn("=", text)
        self.assertEqual(self.device.decode(text), data)

    @settings(max_examples=500, deadline=None)
    @given(st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=24))
    def test_base64url_decoders_agree_on_any_text(self, text):
        self.assertEqual(self.device.decode(text), protocol.decode(text))

    @settings(max_examples=300, deadline=None)
    @given(networks())
    def test_scan_lines_are_deduplicated_strongest_first_and_capped(self, found):
        lines = self.device.scan(found)
        self.assertEqual(lines, [n.line() for n in protocol.select(found)])
        self.assertLessEqual(len(lines), protocol.SCAN_MAX)
        parsed = [protocol.parse_network(line) for line in lines]
        self.assertTrue(all(parsed))
        rssis = [n.rssi for n in parsed]
        self.assertEqual(rssis, sorted(rssis, reverse=True))
        keys = [(n.ssid, n.security) for n in parsed]
        self.assertEqual(len(keys), len(set(keys)))
        for network in parsed:
            self.assertTrue(network.ssid.strip(b"\0"))
            strongest = max(
                n.rssi
                for n in found
                if (n.ssid, n.security) == (network.ssid, network.security)
            )
            self.assertEqual(network.rssi, strongest)

    @settings(max_examples=600, deadline=None)
    @given(
        st.binary(min_size=1, max_size=32).filter(lambda b: b"\0" not in b),
        st.binary(max_size=64).filter(lambda b: b"\0" not in b),
    )
    def test_personal_joins_carry_any_bytes(self, ssid, password):
        parsed = self.device.join(protocol.join_line(ssid, password)[5:])
        self.assertEqual(
            parsed,
            {
                "ssid": ssid,
                "password": password,
                "identity": None,
                "anonymous": None,
                "domain": None,
            },
        )

    @settings(max_examples=600, deadline=None)
    @given(
        st.binary(min_size=1, max_size=32).filter(lambda b: b"\0" not in b),
        st.binary(max_size=130),
        st.binary(max_size=130),
        st.binary(max_size=130),
        st.binary(max_size=256),
    )
    def test_enterprise_joins_agree_with_the_reference(
        self, ssid, password, identity, anonymous, domain
    ):
        arguments = protocol.join_line(ssid, password, identity, anonymous, domain)[5:]
        parsed = self.device.join(arguments)
        self.assertEqual(parsed, protocol.parse_join(arguments))
        if isinstance(parsed, dict):
            self.assertEqual(parsed["password"], password)
            self.assertEqual(parsed["identity"], identity)

    @settings(max_examples=800, deadline=None)
    @given(st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=200))
    def test_any_join_arguments_agree_with_the_reference(self, arguments):
        self.assertEqual(self.device.join(arguments), protocol.parse_join(arguments))

    @settings(max_examples=500, deadline=None)
    @given(st.binary(max_size=40), SECRET, st.binary(max_size=40), st.booleans())
    def test_join_errors_never_carry_a_secret(self, ssid, secret, other, enterprise):
        fields = (
            (ssid, secret, other or b"\x01", b"", b"")
            if enterprise
            else (ssid, secret + b"\x00" + other)
        )
        line = " ".join(protocol.encode(f) for f in fields)
        for arguments in (line, line + " x", line.replace(" ", "  ", 1)):
            reply = self.device.join(arguments)
            if isinstance(reply, str):
                for shown in (secret, protocol.encode(secret).encode()):
                    self.assertNotIn(shown, reply.encode())

    @settings(max_examples=600, deadline=None)
    @given(
        st.booleans(),
        st.integers(-110, 0),
        st.lists(
            st.one_of(
                st.sampled_from([2, 15, 202, 204, 201, 210, 211, 23, 8, 200, 3, "up"]),
                st.integers(0, 300),
            ),
            max_size=8,
        ),
        st.booleans(),
    )
    def test_join_reasons_agree_with_the_reference(self, seen, rssi, events, deadline):
        events = [*events, "deadline"] if deadline else events
        reason, at, text = self.device.watch(seen, rssi, events)
        self.assertEqual((reason, at), protocol.watch(seen, rssi, events))
        self.assertEqual(text, protocol.FAILURE_TEXT.get(reason, ""))
        if deadline:
            self.assertNotEqual(reason, "none")

    @settings(max_examples=300, deadline=None)
    @given(
        st.text(
            st.characters(min_codepoint=33, max_codepoint=126), min_size=1, max_size=12
        ),
        st.binary(min_size=6, max_size=6),
        st.booleans(),
        st.booleans(),
        st.binary(max_size=33).filter(lambda b: b"\0" not in b),
    )
    def test_hello_lines_parse_back(self, name, mac, linked, up, ssid):
        line, hardware = self.device.hello(name, mac, linked, up, ssid)
        self.assertEqual(line, protocol.hello(name, mac, linked, up, ssid))
        self.assertEqual(hardware, mac.hex())
        parsed = protocol.parse_hello(line)
        self.assertEqual(parsed["linked"], linked)
        self.assertEqual(parsed["up"], up)
        self.assertEqual(parsed["ssid"], ssid if len(ssid) <= 32 else b"")

    @settings(max_examples=500, deadline=None)
    @given(
        st.one_of(
            st.text(max_size=40),
            st.builds(
                lambda scheme, host, port, path: f"{scheme}{host}{port}{path}",
                st.sampled_from(["https://", "http://", "wss://", ""]),
                st.text(st.sampled_from("abcXYZ019.-_@[]:"), min_size=0, max_size=20),
                st.one_of(st.just(""), st.integers(-1, 70000).map(lambda p: f":{p}")),
                st.sampled_from(["", "/", "/x", "?q"]),
            ),
        ),
        st.booleans(),
    )
    def test_link_urls_agree_with_the_reference(self, origin, allow_http):
        if "\0" in origin:
            return
        try:
            expected = protocol.link_url(origin, allow_http)
        except ValueError as error:
            with self.assertRaisesRegex(ValueError, str(error)):
                self.device.link(origin, allow_http)
            return
        self.assertEqual(self.device.link(origin, allow_http), expected)
        self.assertTrue(expected.endswith("/api/device/socket"))

    @settings(max_examples=400, deadline=None)
    @given(st.binary(max_size=40).filter(lambda b: b"\0" not in b))
    def test_screen_names_are_printable_ascii(self, ssid):
        shown = self.device.show(ssid)
        self.assertEqual(shown, protocol.display_name(ssid))
        self.assertTrue(all(32 <= ord(c) <= 126 for c in shown))

    @settings(max_examples=300, deadline=None)
    @given(
        st.lists(
            st.one_of(
                st.binary(max_size=60),
                st.sampled_from([b"\n", b"\r\n", b"x" * 800, "é".encode()]),
            ),
            max_size=20,
        ),
        st.integers(1, 253),
    )
    def test_line_stream_matches_the_reference_at_any_chunking(self, pieces, mtu):
        data = b"".join(pieces) + b"\n"
        model = protocol.LineStream()
        expected = model.feed(data)
        events = []
        for offset in range(0, len(data), mtu):
            events += self.device.feed(data[offset : offset + mtu])
        self.assertEqual(events, expected)
        for kind, line in events:
            if kind == "line":
                self.assertLessEqual(len(line), protocol.LINE_MAX)
                self.assertNotIn(b"\n", line)


if __name__ == "__main__":
    unittest.main()
