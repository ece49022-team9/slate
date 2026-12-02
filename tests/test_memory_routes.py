import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from slate.app import app


class MemoryRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = patch.dict(
            os.environ,
            {
                "SLATE_DEVICES": f"file:{self.root / 'devices.json'}",
                "SLATE_MEMORY_DRIVE": str(self.root / "memory"),
                "SLATE_OWNER_KEY": "test-owner-key",
            },
            clear=False,
        )
        self.env.start()
        self.client_cm = TestClient(app)
        self.client = self.client_cm.__enter__()
        invite = self.client.post(
            "/api/owner/invites",
            headers={"Authorization": "Bearer test-owner-key"},
        )
        self.assertEqual(invite.status_code, 200)
        code = invite.json()["link"].split("#invite=")[1]
        signed = self.client.post(
            "/api/owner/session",
            json={"invite": code},
            headers={"X-Slate-Request": "1"},
        )
        self.assertEqual(signed.status_code, 204)

    def tearDown(self) -> None:
        self.client_cm.__exit__(None, None, None)
        self.env.stop()
        self.temp.cleanup()

    def test_requires_owner_auth(self) -> None:
        unauth = TestClient(app)
        self.assertEqual(unauth.get("/api/memory").status_code, 401)
        self.assertEqual(
            self.client.put(
                "/api/memory/notes/preferences/coffee",
                json={"content": "# Coffee\n\n- Oat milk\n"},
            ).status_code,
            403,
        )

    def test_crud_conflict_dream_and_revert_via_http(self) -> None:
        overview = self.client.get("/api/memory")
        self.assertEqual(overview.status_code, 200)
        body = overview.json()
        self.assertEqual(body["stats"]["note_count"], 0)
        rev0 = body["revision"]

        created = self.client.put(
            "/api/memory/notes/preferences/coffee",
            json={
                "content": (
                    "# Coffee\n\n"
                    "- Prefers oat milk lattes "
                    "[source: user:web; added: 2026-12-01; explicit: true]\n"
                ),
                "expected_revision": rev0,
            },
            headers={"X-Slate-Request": "1"},
        )
        self.assertEqual(created.status_code, 200)
        note = created.json()
        self.assertEqual(note["topic"], "preferences/coffee")
        self.assertNotEqual(note["revision"], rev0)

        stale = self.client.put(
            "/api/memory/notes/preferences/coffee",
            json={"content": "# Coffee\n\n- Whole milk\n", "expected_revision": rev0},
            headers={"X-Slate-Request": "1"},
        )
        self.assertEqual(stale.status_code, 409)

        fetched = self.client.get("/api/memory/notes/preferences/coffee")
        self.assertEqual(fetched.status_code, 200)
        self.assertIn("oat milk", fetched.json()["content"])

        app.state.memory.record_conversation(
            "sess-http",
            "Please remember my locker number is 419.",
            "Got it, locker 419.",
        )

        dream = self.client.post(
            "/api/memory/dream",
            json={"use_llm": False},
            headers={"Authorization": "Bearer test-owner-key"},
        )
        self.assertEqual(dream.status_code, 200)
        dream_body = dream.json()
        self.assertTrue(dream_body["added"])
        self.assertFalse(dream_body["reverted"])

        dreams = self.client.get("/api/memory/dreams")
        self.assertEqual(dreams.status_code, 200)
        self.assertEqual(len(dreams.json()["dreams"]), 1)

        reverted = self.client.post(
            f"/api/memory/dreams/{dream_body['id']}/revert",
            headers={"X-Slate-Request": "1"},
        )
        self.assertEqual(reverted.status_code, 200)
        self.assertTrue(reverted.json()["reverted"])

        deleted = self.client.delete(
            "/api/memory/notes/preferences/coffee",
            headers={"X-Slate-Request": "1"},
        )
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(
            self.client.get("/api/memory/notes/preferences/coffee").status_code,
            404,
        )


if __name__ == "__main__":
    unittest.main()
