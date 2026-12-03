import asyncio
import json
import unittest
from pathlib import Path

import httpx
from cryptography import x509
from slate.access.eduroam import CA_MAX, Directory, EduroamError, profile_settings

FIXTURES = Path(__file__).resolve().parent / "fixtures/eduroam"
PROVIDERS = json.loads((FIXTURES / "providers.json").read_text())
EAP_CONFIG = (FIXTURES / "pnc-eap-config.xml").read_bytes()
TTLS_ONLY = EAP_CONFIG.replace(b"<Type>25</Type>", b"<Type>21</Type>")


def directory(config: bytes = EAP_CONFIG, fail: bool = False) -> tuple[Directory, list]:
    calls = []

    def answer(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        calls.append(params)
        if fail:
            return httpx.Response(502)
        if params["action"] == "listAllIdentityProviders":
            return httpx.Response(200, json=PROVIDERS)
        if params["action"] == "listProfiles":
            return httpx.Response(200, json={"status": 1, "data": [{"id": "2091"}]})
        return httpx.Response(200, content=config)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return Directory(client), calls


class ProfileTests(unittest.TestCase):
    def test_reads_peap_mschapv2_ca_server_name_and_outer_identity(self):
        settings = profile_settings(EAP_CONFIG)
        self.assertEqual(settings["server_domain"], "eduroam.pnc.edu")
        self.assertLessEqual(len(settings["ca_pem"]), CA_MAX)
        certificates = x509.load_pem_x509_certificates(settings["ca_pem"].encode())
        self.assertGreaterEqual(len(certificates), 1)

    def test_skips_profiles_slate_cannot_join(self):
        self.assertIsNone(profile_settings(TTLS_ONLY))


class DirectoryTests(unittest.TestCase):
    def test_realm_matches_a_directory_keyword_or_its_subdomain(self):
        found, calls = directory()
        for realm in ("umk.pl", "Stud.UMK.pl", "cs.umk.pl"):
            with self.subTest(realm=realm):
                result = asyncio.run(found.lookup(realm))
                self.assertTrue(result["supported"])
                self.assertEqual(
                    result["institution"], "Nicolaus Copernicus University"
                )
        self.assertEqual(
            sum(call["action"] == "listAllIdentityProviders" for call in calls), 1
        )
        self.assertEqual(
            asyncio.run(found.lookup("purdue.edu")),
            {"found": False, "supported": False},
        )
        with self.assertRaises(ValueError):
            asyncio.run(found.lookup("not a realm"))

    def test_search_by_name_and_settings_by_institution(self):
        found, _ = directory()
        hits = asyncio.run(found.search("purdue north"))
        self.assertEqual(
            hits,
            [
                {
                    "id": "1180",
                    "name": "Purdue University North Central",
                    "country": "US",
                }
            ],
        )
        result = asyncio.run(found.settings("1180"))
        self.assertTrue(result["supported"])
        self.assertEqual(asyncio.run(found.search("")), [])

    def test_a_profile_without_a_server_name_is_not_supported(self):
        found, _ = directory(
            EAP_CONFIG.replace(b"<ServerID>eduroam.pnc.edu</ServerID>", b"")
        )
        self.assertFalse(asyncio.run(found.settings("1180"))["supported"])

    def test_unsupported_methods_and_outages_say_so(self):
        found, _ = directory(TTLS_ONLY)
        result = asyncio.run(found.settings("1180"))
        self.assertEqual(
            result,
            {
                "found": True,
                "supported": False,
                "institution": "Purdue University North Central",
            },
        )
        broken, _ = directory(fail=True)
        with self.assertRaises(EduroamError):
            asyncio.run(broken.lookup("umk.pl"))
