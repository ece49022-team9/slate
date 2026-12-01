from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

SSID_MAX = 32
PASSWORD_MAX = 64
EAP_PASSWORD_MAX = 127
IDENTITY_MAX = 127
DOMAIN_MAX = 253
CA_MAX = 3000
SERIAL_LINE_MAX = 767
BLE_LINE_MAX = 767


def size(value: str) -> int:
    return len(value.encode())


def printable(value: str) -> bool:
    return all(ord(c) >= 0x20 and ord(c) != 0x7F for c in value)


def quote(value: str) -> str:
    if any(c in value for c in "\n\r\x00"):
        raise ValueError("Wi-Fi settings cannot hold line breaks or NUL characters")
    mark = "'" if '"' in value else '"'
    if mark in value:
        raise ValueError(
            "Wi-Fi names, passwords and identities cannot use both quote marks"
        )
    return mark + value + mark


def wifi_command(
    ssid: str,
    password: str,
    identity: str | None = None,
    anonymous_identity: str | None = None,
    server_domain: str | None = None,
) -> str:
    if not ssid or size(ssid) > SSID_MAX:
        raise ValueError("Wi-Fi names are 1 to 32 bytes")
    if identity is None:
        if anonymous_identity or server_domain:
            raise ValueError("an anonymous identity or server domain needs an identity")
        if size(password) > PASSWORD_MAX:
            raise ValueError("Wi-Fi passwords are up to 64 bytes")
        return "net wifi " + " ".join(quote(value) for value in (ssid, password))
    anonymous_identity = anonymous_identity or ""
    server_domain = server_domain or ""
    if not identity or size(identity) > IDENTITY_MAX or not printable(identity):
        raise ValueError("identities are 1 to 127 bytes with no control characters")
    if not password or size(password) > EAP_PASSWORD_MAX or not printable(password):
        raise ValueError(
            "enterprise passwords are 1 to 127 bytes with no control characters"
        )
    if size(anonymous_identity) > IDENTITY_MAX or not printable(anonymous_identity):
        raise ValueError(
            "anonymous identities are up to 127 bytes with no control characters"
        )
    if len(server_domain) > DOMAIN_MAX or any(
        not 0x20 < ord(c) < 0x7F for c in server_domain
    ):
        raise ValueError("server domains are up to 253 printable ASCII characters")
    fields = [ssid, password, identity]
    if server_domain:
        fields += [anonymous_identity, server_domain]
    elif anonymous_identity:
        fields.append(anonymous_identity)
    return "net wifi " + " ".join(quote(value) for value in fields)


def ca_commands(pem: bytes) -> list[str]:
    certificates = x509.load_pem_x509_certificates(pem)
    lines = [
        line
        for certificate in certificates
        for line in certificate.public_bytes(Encoding.PEM).decode().splitlines()
    ]
    if sum(len(line) + 1 for line in lines) > CA_MAX:
        raise ValueError("the CA certificate file is over 3000 bytes as PEM")
    return ["net ca clear", *(f"net ca add {line}" for line in lines)]
