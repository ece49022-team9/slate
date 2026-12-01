import base64
import logging
import re
import time
import xml.etree.ElementTree as ElementTree

import httpx
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

logger = logging.getLogger("slate.access.eduroam")
CAT = "https://cat.eduroam.org/user/API.php"
DIRECTORY_SECONDS = 24 * 3600
REALM = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")
PEAP = "25"
MSCHAPV2 = "26"
CA_MAX = 3000


class EduroamError(Exception):
    pass


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def children(element: ElementTree.Element, name: str) -> list[ElementTree.Element]:
    return [child for child in element.iter() if local(child.tag) == name]


def text(element: ElementTree.Element, name: str) -> str:
    found = children(element, name)
    return (found[0].text or "").strip() if found else ""


def realms(provider: dict) -> set[str]:
    found = set()
    for group in provider.get("keywords") or []:
        for keyword in group if isinstance(group, list) else [group]:
            keyword = str(keyword).strip().lower()
            if REALM.fullmatch(keyword):
                found.add(keyword)
    return found


def matches(provider: dict, realm: str) -> bool:
    return any(
        realm == known or realm.endswith("." + known) for known in realms(provider)
    )


def pem_chain(encoded: list[str]) -> str:
    certificates = []
    for value in encoded:
        try:
            certificates.append(x509.load_der_x509_certificate(base64.b64decode(value)))
        except ValueError:
            logger.warning("slate.eduroam: skipped an unreadable CA certificate")
    roots = [cert for cert in certificates if cert.issuer == cert.subject]
    for chosen in (certificates, roots, roots[:1]):
        pem = "".join(cert.public_bytes(Encoding.PEM).decode() for cert in chosen)
        if chosen and len(pem) <= CA_MAX:
            return pem
    return ""


def profile_settings(document: bytes) -> dict | None:
    root = ElementTree.fromstring(document)
    for method in children(root, "AuthenticationMethod"):
        eap = children(method, "EAPMethod")
        types = [text(entry, "Type") for entry in eap]
        if not types or types[0] != PEAP or MSCHAPV2 not in types[1:]:
            continue
        server = children(method, "ServerSideCredential")
        if not server:
            continue
        encoded = [
            (entry.text or "").strip()
            for entry in children(server[0], "CA")
            if entry.get("format") == "X.509"
        ]
        server_ids = [
            (entry.text or "").strip() for entry in children(server[0], "ServerID")
        ]
        return {
            "ca_pem": pem_chain(encoded),
            "server_domain": next((value for value in server_ids if value), ""),
            "anonymous_identity": text(root, "OuterIdentity"),
        }
    return None


class Directory:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self.client = client or httpx.AsyncClient(timeout=20, follow_redirects=True)
        self.providers: list[dict] = []
        self.loaded_at = float("-inf")

    async def call(self, **params: str) -> httpx.Response:
        try:
            response = await self.client.get(
                CAT, params={"api_version": "2", "lang": "en", **params}
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            logger.warning("slate.eduroam: directory call %s failed: %r", params, error)
            raise EduroamError("Couldn't reach the eduroam directory") from error
        return response

    async def load(self) -> list[dict]:
        if time.monotonic() - self.loaded_at > DIRECTORY_SECONDS:
            response = await self.call(action="listAllIdentityProviders")
            self.providers = response.json()
            self.loaded_at = time.monotonic()
        return self.providers

    async def search(self, query: str) -> list[dict]:
        words = query.strip().lower().split()
        if not words or len(query) > 100:
            return []
        found = []
        for provider in await self.load():
            haystack = " ".join(
                [provider.get("title", "")]
                + [
                    str(keyword)
                    for group in provider.get("keywords") or []
                    for keyword in (group if isinstance(group, list) else [group])
                ]
            ).lower()
            if all(word in haystack for word in words):
                found.append(
                    {
                        "id": str(provider["id"]),
                        "name": provider["title"],
                        "country": provider.get("country", ""),
                    }
                )
        return sorted(found, key=lambda entry: (len(entry["name"]), entry["name"]))[:8]

    async def settings(self, provider_id: str) -> dict:
        provider = next(
            (entry for entry in await self.load() if str(entry["id"]) == provider_id),
            None,
        )
        if provider is None:
            raise ValueError("No such institution in the eduroam directory")
        listed = (await self.call(action="listProfiles", idp=provider_id)).json()
        for profile in listed.get("data") or []:
            document = await self.call(
                action="downloadInstaller",
                device="eap-config",
                profile=str(profile["id"]),
            )
            settings = profile_settings(document.content)
            if (
                settings is not None
                and settings["ca_pem"]
                and settings["server_domain"]
            ):
                logger.info(
                    "slate.eduroam: profile %s of %s fits Slate",
                    profile["id"],
                    provider["title"],
                )
                return {
                    "found": True,
                    "supported": True,
                    "institution": provider["title"],
                    **settings,
                }
        return {"found": True, "supported": False, "institution": provider["title"]}

    async def lookup(self, realm: str) -> dict:
        realm = realm.strip().lower()
        if not REALM.fullmatch(realm):
            raise ValueError("Give the part after @, such as purdue.edu")
        for provider in await self.load():
            if matches(provider, realm):
                return await self.settings(str(provider["id"]))
        return {"found": False, "supported": False}
