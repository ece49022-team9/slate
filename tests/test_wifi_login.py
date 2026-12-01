"""Run firmware/main/wifi_login.cpp on the host against slate.wifi's commands."""

import datetime
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID
from hypothesis import given, settings
from hypothesis import strategies as st
from slate.wifi import CA_MAX, ca_commands, quote, wifi_command

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE = ROOT / "firmware/main"
HARNESS = ROOT / "tests/firmware_host/wifi_login_harness.cpp"


class Parser:
    def __init__(self, binary: Path):
        self.process = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )

    def ask(self, query: str) -> str:
        self.process.stdin.write(query + "\n")
        self.process.stdin.flush()
        return self.process.stdout.readline().rstrip("\n")

    def wifi(self, arguments: str | bytes) -> dict | str:
        data = arguments.encode() if isinstance(arguments, str) else arguments
        reply = self.ask("wifi " + data.hex())
        kind, *rest = reply.split("\t")
        if kind == "error":
            return rest[0]
        self.assert_ok(kind, reply)
        names = ("ssid", "password", "identity", "anonymous", "domain")
        return {
            name: None
            if value == "-"
            else bytes.fromhex(value[1:]).decode(errors="surrogateescape")
            for name, value in zip(names, rest, strict=True)
        }

    def ca(self, line: str, staged: int) -> str | None:
        reply = self.ask(f"ca {staged} {line.encode().hex()}")
        if reply == "ok":
            return None
        return reply.split("\t")[1]

    def record(self, *fields: str) -> bytes | str:
        reply = self.ask("record " + ",".join(f.encode().hex() for f in fields))
        kind, rest = reply.split("\t")
        return bytes.fromhex(rest) if kind == "ok" else rest

    def decode(self, data: bytes) -> tuple[str, ...] | str:
        reply = self.ask("decode " + data.hex())
        kind, *rest = reply.split("\t")
        if kind == "error":
            return rest[0]
        self.assert_ok(kind, reply)
        return tuple(
            bytes.fromhex(v[1:]).decode(errors="surrogateescape") for v in rest
        )

    def ca_key(self, pem: bytes) -> tuple[str, bool]:
        key, valid = self.ask("cakey " + pem.hex()).split("\t")
        return key, valid == "1"

    @staticmethod
    def assert_ok(kind: str, reply: str) -> None:
        if kind != "ok":
            raise AssertionError(f"unexpected harness reply {reply!r}")

    def close(self) -> None:
        self.process.stdin.close()
        self.process.wait(10)


def command(*fields: str) -> str:
    return wifi_command(*fields).removeprefix("net wifi ")


def personal(ssid: str, password: str) -> dict:
    return {
        "ssid": ssid,
        "password": password,
        "identity": None,
        "anonymous": None,
        "domain": None,
    }


def enterprise(
    ssid: str, password: str, identity: str, anonymous: str = "", domain: str = ""
) -> dict:
    return {
        "ssid": ssid,
        "password": password,
        "identity": identity,
        "anonymous": anonymous,
        "domain": domain,
    }


def certificate(key, name: str) -> bytes:
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    built = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return built.public_bytes(Encoding.PEM)


WIRE = st.characters(blacklist_categories=("Cs",), blacklist_characters="\n\r\x00")
ONE_QUOTE = st.text(WIRE, max_size=140).filter(lambda v: not ('"' in v and "'" in v))
DOMAIN = st.text(
    st.characters(min_codepoint=0x21, max_codepoint=0x7E).filter(
        lambda c: c not in "\"'"
    ),
    max_size=260,
)


@unittest.skipUnless(shutil.which("g++"), "host C++ compiler unavailable")
class WifiLoginParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="slate-wifi-")
        cls.addClassCleanup(cls.directory.cleanup)
        binary = Path(cls.directory.name) / "wifi_login"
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
                str(FIRMWARE / "wifi_login.cpp"),
                "-o",
                str(binary),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        cls.parser = Parser(binary)
        cls.addClassCleanup(cls.parser.close)

    def test_personal_commands_parse_as_before(self):
        cases = {
            '"Home" "secret"': personal("Home", "secret"),
            "Home secret": personal("Home", "secret"),
            "Home secret   ": personal("Home", "secret"),
            '\'My "Net"\' "p w"': personal('My "Net"', "p w"),
            '"Open" ""': personal("Open", ""),
            '"' + "s" * 32 + '" "' + "p" * 64 + '"': personal("s" * 32, "p" * 64),
        }
        for arguments, fields in cases.items():
            with self.subTest(arguments=arguments):
                self.assertEqual(self.parser.wifi(arguments), fields)

    def test_enterprise_commands_carry_identity_anonymous_and_domain(self):
        cases = {
            '"eduroam" "pw" "user@purdue.edu"': enterprise(
                "eduroam", "pw", "user@purdue.edu"
            ),
            '"eduroam" "pw" "user@purdue.edu" "anonymous@purdue.edu"': enterprise(
                "eduroam", "pw", "user@purdue.edu", "anonymous@purdue.edu"
            ),
            '"eduroam" "pw" "user@purdue.edu" "" "radius.purdue.edu"': enterprise(
                "eduroam", "pw", "user@purdue.edu", "", "radius.purdue.edu"
            ),
            '"eduroam" "' + "p" * 127 + '" "u"': enterprise("eduroam", "p" * 127, "u"),
            '"eduroam" "pw" "' + "u" * 127 + '"': enterprise(
                "eduroam", "pw", "u" * 127
            ),
        }
        for arguments, fields in cases.items():
            with self.subTest(arguments=arguments):
                self.assertEqual(self.parser.wifi(arguments), fields)

    def test_rejections_name_the_problem_without_echoing_secrets(self):
        cases = {
            "": "missing network name",
            '"" "pw"': "missing network name",
            '"Home"': "missing password",
            '"Home" "pw': "unclosed quote",
            '"' + "s" * 33 + '" "pw"': "network name over 32 bytes",
            '"Home" "' + "p" * 65 + '"': "password over 64 bytes",
            '"eduroam" "pw" ""': "identity empty",
            '"eduroam" "" "user"': "enterprise password empty",
            '"eduroam" "' + "p" * 128 + '" "u"': "enterprise password over 127 bytes",
            '"eduroam" "pw" "' + "u" * 128 + '"': "identity over 127 bytes",
            '"eduroam" "pw" "u" "'
            + "a" * 128
            + '"': "anonymous identity over 127 bytes",
            '"eduroam" "pw" "u" "" "' + "d" * 254 + '"': "server domain over 253 bytes",
            '"eduroam" "pw" "u" "" "a b"': "server domain must be printable ASCII",
            '"eduroam" "pw" "u\tx"': "identity has a control character",
            '"eduroam" "p\tw" "u"': "enterprise password has a control character",
            '"eduroam" "pw" "u" "a\x7f"': "anonymous identity has a control character",
            "a b c d e f": "too many fields",
        }
        for arguments, problem in cases.items():
            with self.subTest(arguments=arguments):
                self.assertEqual(self.parser.wifi(arguments), problem)
        self.assertNotIn("hunter2", self.parser.wifi('"eduroam" "hunter2\t" "u"'))

    @settings(max_examples=400, deadline=None)
    @given(ONE_QUOTE, ONE_QUOTE)
    def test_personal_commands_round_trip_or_fail_together(self, ssid, password):
        try:
            arguments = command(ssid, password)
        except ValueError:
            parsed = self.parser.wifi(quote(ssid) + " " + quote(password))
            self.assertIsInstance(parsed, str)
            return
        self.assertEqual(self.parser.wifi(arguments), personal(ssid, password))

    @settings(max_examples=600, deadline=None)
    @given(ONE_QUOTE, ONE_QUOTE, ONE_QUOTE, ONE_QUOTE, DOMAIN)
    def test_enterprise_commands_round_trip_or_fail_together(
        self, ssid, password, identity, anonymous, domain
    ):
        try:
            arguments = command(ssid, password, identity, anonymous, domain)
        except ValueError:
            raw = " ".join(
                quote(v) for v in (ssid, password, identity, anonymous, domain)
            )
            self.assertIsInstance(self.parser.wifi(raw), str)
            return
        self.assertEqual(
            self.parser.wifi(arguments),
            enterprise(ssid, password, identity, anonymous, domain),
        )

    @settings(max_examples=800, deadline=None)
    @given(st.binary(max_size=900).map(lambda b: b.replace(b"\n", b" ")))
    def test_any_line_parses_to_bounded_fields_or_an_error(self, data):
        parsed = self.parser.wifi(data)
        if isinstance(parsed, str):
            return
        raw = {
            k: v.encode(errors="surrogateescape") if v is not None else None
            for k, v in parsed.items()
        }
        self.assertTrue(0 < len(raw["ssid"]) <= 32)
        if raw["identity"] is None:
            self.assertLessEqual(len(raw["password"]), 64)
            self.assertIsNone(raw["anonymous"])
            self.assertIsNone(raw["domain"])
        else:
            self.assertTrue(0 < len(raw["identity"]) <= 127)
            self.assertTrue(0 < len(raw["password"]) <= 127)
            self.assertLessEqual(len(raw["anonymous"]), 127)
            self.assertLessEqual(len(raw["domain"]), 253)
            for value in (raw["identity"], raw["password"], raw["anonymous"]):
                self.assertFalse(any(b < 0x20 or b == 0x7F for b in value))
            self.assertFalse(any(b <= 0x20 or b >= 0x7F for b in raw["domain"]))

    def test_ca_lines_are_bounded_printable_and_capped(self):
        self.assertIsNone(self.parser.ca("-----BEGIN CERTIFICATE-----", 0))
        self.assertIsNone(self.parser.ca("A" * 76, CA_MAX - 77))
        self.assertEqual(self.parser.ca("", 0), "empty line")
        self.assertEqual(self.parser.ca("A" * 77, 0), "line over 76 bytes")
        self.assertEqual(self.parser.ca("AB\tC", 0), "line must be printable ASCII")
        self.assertEqual(
            self.parser.ca("A" * 76, CA_MAX - 76), "certificate over 3000 bytes"
        )

    def test_ca_commands_stage_every_line_the_board_accepts(self):
        root = certificate(rsa.generate_private_key(65537, 4096), "Purdue Test Root")
        small = certificate(ec.generate_private_key(ec.SECP256R1()), "Small Root")
        for pem in (root, small, small + root, b"junk before\n" + small + b"after\n"):
            with self.subTest(size=len(pem)):
                lines = ca_commands(pem)
                self.assertEqual(lines[0], "net ca clear")
                staged = 0
                for line in lines[1:]:
                    body = line.removeprefix("net ca add ")
                    self.assertIsNone(self.parser.ca(body, staged))
                    staged += len(body) + 1
                rebuilt = "".join(
                    line.removeprefix("net ca add ") + "\n" for line in lines[1:]
                ).encode()
                self.assertEqual(
                    x509.load_pem_x509_certificates(rebuilt),
                    x509.load_pem_x509_certificates(pem),
                )
        with self.assertRaises(ValueError):
            ca_commands(root + root)
        with self.assertRaises(ValueError):
            ca_commands(b"not a certificate")

    @settings(max_examples=400, deadline=None)
    @given(
        st.text(WIRE, min_size=1, max_size=32).filter(lambda v: len(v.encode()) <= 32),
        st.text(WIRE, max_size=127).filter(lambda v: len(v.encode()) <= 127),
        st.text(WIRE, max_size=127).filter(lambda v: len(v.encode()) <= 127),
        st.text(WIRE, max_size=127).filter(lambda v: len(v.encode()) <= 127),
        st.text(WIRE, max_size=253).filter(lambda v: len(v.encode()) <= 253),
        st.one_of(st.just(""), st.binary(max_size=64).map(lambda b: b.hex())),
    )
    def test_saved_records_round_trip(
        self, ssid, password, identity, anonymous, domain, ca
    ):
        key = self.parser.ca_key(ca.encode())[0] if ca else ""
        fields = [ssid, password, identity, anonymous, domain, key]
        encoded = self.parser.record(*fields)
        self.assertIsInstance(encoded, bytes)
        self.assertEqual(self.parser.decode(encoded), tuple(fields))

    def test_records_refuse_oversized_fields_and_damage(self):
        good = self.parser.record("eduroam", "pw", "p@purdue.edu", "", "", "")
        self.assertEqual(self.parser.record("s" * 33, "", "", "", "", ""), "too long")
        self.assertEqual(self.parser.record("s", "p" * 128, "", "", "", ""), "too long")
        self.assertEqual(
            self.parser.record("s", "", "", "", "", "ca" + "0" * 9), "too long"
        )
        cases = {
            b"": "unknown record version",
            b"\x02" + good[1:]: "unknown record version",
            good[:-1]: "record cut short",
            good + b"x": "record has trailing bytes",
            b"\x01\x00pw\x00\x00\x00\x00\x00": "record has no network name",
            b"\x01" + b"s" * 33 + b"\x00\x00\x00\x00\x00\x00": "record field too long",
            b"\x01s\x00\x00\x00\x00\x00cazzzzzzzz\x00": "record has a bad CA key",
        }
        for data, problem in cases.items():
            with self.subTest(data=data):
                self.assertEqual(self.parser.decode(data), problem)

    @settings(max_examples=300, deadline=None)
    @given(st.binary(max_size=800))
    def test_damaged_records_never_decode_out_of_bounds(self, data):
        decoded = self.parser.decode(b"\x01" + data)
        if isinstance(decoded, tuple):
            self.assertTrue(decoded[0])
            limits = (32, 127, 127, 127, 253, 10)
            for value, limit in zip(decoded, limits, strict=True):
                self.assertLessEqual(len(value.encode(errors="surrogateescape")), limit)

    def test_ca_keys_name_the_content(self):
        root = certificate(ec.generate_private_key(ec.SECP256R1()), "Root A")
        other = certificate(ec.generate_private_key(ec.SECP256R1()), "Root B")
        key, valid = self.parser.ca_key(root)
        self.assertTrue(valid)
        self.assertRegex(key, r"^ca[0-9a-f]{8}$")
        self.assertEqual(self.parser.ca_key(root), (key, True))
        self.assertNotEqual(self.parser.ca_key(other)[0], key)
        self.assertEqual(self.parser.ca_key(b"")[0], "ca811c9dc5")


class WifiCommandTests(unittest.TestCase):
    def test_personal_command_keeps_the_old_shape(self):
        self.assertEqual(wifi_command("Home", "secret"), 'net wifi "Home" "secret"')
        self.assertEqual(wifi_command('My "Net"', "pw"), 'net wifi \'My "Net"\' "pw"')

    def test_enterprise_command_drops_trailing_empty_fields(self):
        self.assertEqual(
            wifi_command("eduroam", "pw", "user@purdue.edu"),
            'net wifi "eduroam" "pw" "user@purdue.edu"',
        )
        self.assertEqual(
            wifi_command("eduroam", "pw", "user@purdue.edu", "anonymous@purdue.edu"),
            'net wifi "eduroam" "pw" "user@purdue.edu" "anonymous@purdue.edu"',
        )
        self.assertEqual(
            wifi_command("eduroam", "pw", "user@purdue.edu", None, "radius.purdue.edu"),
            'net wifi "eduroam" "pw" "user@purdue.edu" "" "radius.purdue.edu"',
        )

    def test_rejects_what_the_board_would_reject(self):
        for arguments in (
            ("", "pw"),
            ("s" * 33, "pw"),
            ("Home", "p" * 65),
            ("Home", "pw", None, "anonymous@purdue.edu"),
            ("Home", "pw", None, None, "radius.purdue.edu"),
            ("eduroam", "", "user"),
            ("eduroam", "pw", ""),
            ("eduroam", "pw\n", "user"),
            ("Home\n", "pw"),
            ("both\"'", "pw"),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                wifi_command(*arguments)


if __name__ == "__main__":
    unittest.main()
