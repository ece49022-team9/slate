"""Slate setup protocol v2: the line stream the web app speaks over Bluetooth and
USB serial. This is the reference the firmware's setup_line.cpp is tested
against and the source of tests/vectors/setup_protocol.json."""

import base64
import re
from dataclasses import dataclass

LINE_MAX = 767
SCAN_MAX = 12
WEAK_RSSI = -75
SECURITIES = (
    "open",
    "wep",
    "wpa",
    "wpa2",
    "wpa3",
    "wpa2-wpa3",
    "enterprise",
    "other",
)
HANDSHAKE = {2, 15, 202, 204}
MISSING = {201, 210, 211}
FAILURE_TEXT = {
    "wrong_password": "Wrong Wi-Fi password",
    "not_found": "Network not found",
    "rejected": "Wi-Fi sign-in rejected",
    "weak_signal": "Wi-Fi signal too weak",
    "no_address": "No address from Wi-Fi",
    "timeout": "Wi-Fi join timed out",
}
B64URL = re.compile(r"[A-Za-z0-9_-]*")


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def decode(text: str) -> bytes | None:
    if len(text) % 4 == 1 or not B64URL.fullmatch(text):
        return None
    data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    return data if encode(data) == text else None


@dataclass(frozen=True)
class Network:
    ssid: bytes
    rssi: int
    security: str
    channel: int

    def line(self) -> str:
        return f"net {self.rssi} {self.security} {self.channel} {encode(self.ssid)}"


def order(network: Network) -> tuple:
    return (
        -network.rssi,
        network.ssid,
        SECURITIES.index(network.security),
        network.channel,
    )


def select(networks: list[Network]) -> list[Network]:
    best: dict[tuple[bytes, str], Network] = {}
    for network in networks:
        if len(network.ssid) > 32 or not network.ssid.strip(b"\0"):
            continue
        key = (network.ssid, network.security)
        if key not in best or order(network) < order(best[key]):
            best[key] = network
    return sorted(best.values(), key=order)[:SCAN_MAX]


def parse_network(line: str) -> Network | None:
    parts = line.split(" ")
    if len(parts) != 5 or parts[0] != "net" or parts[2] not in SECURITIES:
        return None
    ssid = decode(parts[4])
    if ssid is None or not re.fullmatch(r"-?\d+", parts[1]) or not parts[3].isdigit():
        return None
    return Network(ssid, int(parts[1]), parts[2], int(parts[3]))


def join_line(
    ssid: bytes,
    password: bytes,
    identity: bytes | None = None,
    anonymous: bytes | None = None,
    domain: bytes | None = None,
) -> str:
    fields = [ssid, password]
    if identity is not None:
        fields += [identity, anonymous or b"", domain or b""]
        while len(fields) > 3 and not fields[-1]:
            fields.pop()
    return "join " + " ".join(encode(field) for field in fields)


def printable(value: bytes) -> bool:
    return not any(byte < 0x20 or byte == 0x7F for byte in value)


def parse_join(arguments: str) -> dict | str:
    parts = arguments.split(" ")[:6]
    if len(parts) > 5:
        return "too many fields"
    enterprise = len(parts) > 2
    specs = [
        (
            32,
            "network name over 32 bytes",
            "network name is not base64url",
            "network name has a zero byte",
        ),
        (
            127,
            "enterprise password over 127 bytes"
            if enterprise
            else "password over 64 bytes",
            "password is not base64url",
            "password has a zero byte",
        ),
        (
            127,
            "identity over 127 bytes",
            "identity is not base64url",
            "identity has a control character",
        ),
        (
            127,
            "anonymous identity over 127 bytes",
            "anonymous identity is not base64url",
            "anonymous identity has a control character",
        ),
        (
            253,
            "server domain over 253 bytes",
            "server domain is not base64url",
            "server domain must be printable ASCII",
        ),
    ]
    values = []
    for text, (limit, too_long, not_b64, zero) in zip(parts, specs, strict=False):
        size = len(text) // 4 * 3 + max(0, len(text) % 4 - 1)
        if size > limit:
            return too_long
        value = decode(text)
        if value is None:
            return not_b64
        if b"\0" in value:
            return zero
        values.append(value)
    ssid = values[0]
    if not ssid:
        return "missing network name"
    if len(values) < 2:
        return "missing password"
    password = values[1]
    if not enterprise:
        if len(password) > 64:
            return "password over 64 bytes"
        return {
            "ssid": ssid,
            "password": password,
            "identity": None,
            "anonymous": None,
            "domain": None,
        }
    identity = values[2]
    anonymous = values[3] if len(values) > 3 else b""
    domain = values[4] if len(values) > 4 else b""
    if not identity:
        return "identity empty"
    if not printable(identity):
        return "identity has a control character"
    if not password:
        return "enterprise password empty"
    if not printable(password):
        return "enterprise password has a control character"
    if not printable(anonymous):
        return "anonymous identity has a control character"
    if any(byte <= 0x20 or byte >= 0x7F for byte in domain):
        return "server domain must be printable ASCII"
    return {
        "ssid": ssid,
        "password": password,
        "identity": identity,
        "anonymous": anonymous,
        "domain": domain,
    }


def watch(seen: bool, rssi: int, events: list[int | str]) -> tuple[str, int]:
    """Replay a join's radio events: disconnect reasons, "up" for association,
    "deadline" for the join timer. Returns the failure and the event that
    decided it, or ("none", -1)."""
    rssi = max(-128, min(127, rssi))
    weak = seen and rssi < WEAK_RSSI
    associated = False
    handshakes = missing = 0
    for index, event in enumerate(events):
        if event == "up":
            associated = True
            continue
        if event == "deadline":
            if associated:
                return "no_address", index
            if weak:
                return "weak_signal", index
            if handshakes:
                return "wrong_password", index
            if missing:
                return "not_found", index
            return "timeout", index
        associated = False
        if event == 23:
            return "rejected", index
        if event in HANDSHAKE:
            handshakes += 1
            if handshakes >= 2 and seen:
                return ("weak_signal" if weak else "wrong_password"), index
        elif event in MISSING:
            missing += 1
            if missing >= (2 if seen else 1):
                return ("weak_signal" if weak else "not_found"), index
    return "none", -1


def hello(name: str, mac: bytes, linked: bool, up: bool, ssid: bytes) -> str:
    shown = encode(ssid) if 0 < len(ssid) <= 32 else ""
    return (
        f"hello v=2 name={name} mac={mac.hex(':')} linked={int(linked)} "
        f"net={'up' if up else 'down'} ssid={shown}"
    )


def parse_hello(line: str) -> dict | None:
    parts = line.split(" ")
    if parts[:2] != ["hello", "v=2"]:
        return None
    fields = dict(part.split("=", 1) for part in parts[2:] if "=" in part)
    ssid = decode(fields.get("ssid", ""))
    return {
        "name": fields.get("name", ""),
        "mac": fields.get("mac", ""),
        "linked": fields.get("linked") == "1",
        "up": fields.get("net") == "up",
        "ssid": ssid or b"",
    }


def hardware_id(mac: bytes) -> str:
    return mac.hex()


HOST = re.compile(r"[A-Za-z0-9.-]+")


def link_url(origin: str, allow_http: bool) -> str:
    if origin.startswith("https://"):
        scheme, rest = "wss", origin[8:]
    elif allow_http and origin.startswith("http://"):
        scheme, rest = "ws", origin[7:]
    else:
        raise ValueError(
            "origin must be http or https" if allow_http else "origin must be https"
        )
    host = re.match(r"[^:/]*", rest).group()
    if (
        not host
        or len(host) > 253
        or not HOST.fullmatch(host)
        or host[0] in ".-"
        or host[-1] in ".-"
    ):
        raise ValueError("origin host is invalid")
    rest = rest[len(host) :]
    port = ""
    if rest.startswith(":"):
        digits = re.match(r"\d{0,6}", rest[1:]).group()
        if not digits or not 1 <= int(digits) <= 65535:
            raise ValueError("origin port is invalid")
        port = f":{int(digits)}"
        rest = rest[1 + len(digits) :]
    if rest:
        raise ValueError("origin has a path")
    return f"{scheme}://{host.lower()}{port}/api/device/socket"


SHOWN = {
    0x2018: "'",
    0x2019: "'",
    0x201B: "'",
    0x2032: "'",
    0x201C: '"',
    0x201D: '"',
    0x2013: "-",
    0x2014: "-",
    0x00A0: " ",
}


def display_name(ssid: bytes, limit: int = 64) -> str:
    shown = []
    at = 0
    while at < len(ssid) and len(shown) < limit:
        first = ssid[at]
        at += 1
        if first < 0x80:
            shown.append(chr(first) if 32 <= first <= 126 else "?")
            continue
        extra = (
            3
            if 0xF0 <= first <= 0xF4
            else 2
            if 0xE0 <= first <= 0xEF
            else 1
            if 0xC2 <= first <= 0xDF
            else -1
        )
        if extra < 0:
            shown.append("?")
            continue
        code = first & (0x3F >> extra)
        valid = True
        for _ in range(extra):
            if at >= len(ssid) or ssid[at] & 0xC0 != 0x80:
                valid = False
                break
            code = code << 6 | ssid[at] & 0x3F
            at += 1
        minimum = (0x80, 0x800, 0x10000)[extra - 1]
        if not valid or code < minimum or code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
            shown.append("?")
            continue
        shown.append(SHOWN.get(code, "?"))
    return "".join(shown)


def valid_line(data: bytes) -> bool:
    if any(byte in (0, 10, 13) for byte in data):
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


class LineStream:
    """The device's line buffer: bytes in, whole lines out."""

    def __init__(self):
        self.buffer = bytearray()
        self.overflow = False

    def feed(self, data: bytes) -> list[tuple[str, bytes]]:
        events = []
        for byte in data:
            if byte != 10:
                if len(self.buffer) < LINE_MAX:
                    self.buffer.append(byte)
                else:
                    self.overflow = True
                continue
            line = bytes(self.buffer)
            overflow = self.overflow
            self.buffer.clear()
            self.overflow = False
            if overflow:
                events.append(("long", b""))
                continue
            if line.endswith(b"\r"):
                line = line[:-1]
            if not line:
                continue
            events.append(("line", line) if valid_line(line) else ("invalid", b""))
        return events


class ReplyStream:
    """The web app's side: notification chunks in, reply lines out."""

    def __init__(self):
        self.buffer = bytearray()

    def feed(self, chunk: bytes) -> list[str]:
        self.buffer += chunk
        lines = []
        while (end := self.buffer.find(b"\n")) >= 0:
            lines.append(self.buffer[:end].decode())
            del self.buffer[: end + 1]
        return lines


def parse_reply(line: str) -> dict:
    parts = line.split(" ")
    word, rest = parts[0], parts[1:]
    if word == "hello" and (fields := parse_hello(line)) is not None:
        return {"kind": "hello", **fields, "ssid": fields["ssid"].hex()}
    if word == "net" and (network := parse_network(line)) is not None:
        return {
            "kind": "net",
            "rssi": network.rssi,
            "security": network.security,
            "channel": network.channel,
            "ssid": network.ssid.hex(),
        }
    if word == "scan" and rest[:1] == ["end"] and len(rest) == 2 and rest[1].isdigit():
        return {"kind": "scan_end", "count": int(rest[1])}
    if (
        word == "linked"
        and len(rest) == 2
        and re.fullmatch(r"[0-9a-f]{64}", rest[0])
        and re.fullmatch(r"[0-9a-f]{12}", rest[1])
    ):
        return {"kind": "linked", "verifier": rest[0], "hardware_id": rest[1]}
    if word == "joined" and len(rest) == 1:
        return {"kind": "joined", "ip": rest[0]}
    if word == "saved" and len(rest) == 2 and rest[1] in ("personal", "enterprise"):
        ssid = decode(rest[0])
        if ssid:
            return {"kind": "saved", "ssid": ssid.hex(), "security": rest[1]}
    if (
        word == "networks"
        and rest[:1] == ["end"]
        and len(rest) == 2
        and rest[1].isdigit()
    ):
        return {"kind": "networks_end", "count": int(rest[1])}
    if word == "forgot" and len(rest) == 1 and (ssid := decode(rest[0])):
        return {"kind": "forgot", "ssid": ssid.hex()}
    if word in ("joining", "online", "done", "erased") and not rest:
        return {"kind": word}
    if word == "error" and rest and rest[0]:
        return {"kind": "error", "word": rest[0], "detail": " ".join(rest[1:])}
    return {"kind": "other", "line": line}
