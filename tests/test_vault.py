import asyncio
import json
import logging
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import websockets
from fastapi.testclient import TestClient
from slate.access.vault import MASKED_PREVIEW, site_matches_url
from slate.agent.device_mcp import build_server
from slate.app import app
from slate.tasks.judge import RunTrace
from slate.tasks.service import Scope

CHANGE = {"X-Slate-Request": "1"}
OWNER_KEY = "test-owner-encryption-key-for-vault"
AGENT_KEY = "test-agent-bearer-key-for-vault"


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


class FakeAgent:
    timings: dict = {}
    last_run: dict = {}

    async def run(self, message, progress, *, device_context, place=None):
        return "Hello."

    async def close(self):
        pass


@contextmanager
def service(devices_spec: str = "memory", extra_env: dict[str, str] | None = None):
    env = {
        "SLATE_DEVICES": devices_spec,
        "SLATE_PUBLIC_URL": "",
        "SLATE_OWNER_KEY": OWNER_KEY,
        "SLATE_AGENT_KEY": AGENT_KEY,
        "SLATE_VAULT_KEY": "",
        "SLATE_BROWSER_CDP_URL": "",
    }
    if extra_env:
        env.update(extra_env)
    with (
        patch.dict(os.environ, env),
        patch("slate.voice.session.create_agent", return_value=FakeAgent()),
        TestClient(app, base_url="https://slate.test") as client,
    ):
        client.app.state.voice.weather = None
        yield client


def sign_in_owner(client: TestClient) -> None:
    invite = asyncio.run(client.app.state.devices.invite())
    response = client.post(
        "/api/owner/session", json={"invite": invite}, headers=CHANGE
    )
    assert response.status_code == 204, response.text


def open_turn_scope(client: TestClient, token: str = "scope-vault-test-token") -> str:
    client.app.state.tasks.open_scope(
        token,
        Scope(
            kind="turn",
            trace=RunTrace(),
            turn_id="turn-vault-1",
            device_id="0123456789abcdef",
            session_id="sess-vault-1",
        ),
    )
    return token


class FakeCdpServer:
    def __init__(self, page_url: str) -> None:
        self.page_url = page_url
        self.received_expressions: list[str] = []
        self.port = 0
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> str:
        def run():
            asyncio.set_event_loop(self._loop)
            self._stop = asyncio.Event()
            self._loop.run_until_complete(self._serve())

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        assert self._ready.wait(timeout=5)
        return f"ws://127.0.0.1:{self.port}/devtools/browser/ROOT"

    async def _serve(self) -> None:
        def process_request(_connection, request):
            if request.path == "/json/list":
                body = json.dumps(
                    [
                        {
                            "type": "page",
                            "url": self.page_url,
                            "webSocketDebuggerUrl": (
                                f"ws://127.0.0.1:{self.port}/devtools/page/PAGE1"
                            ),
                        }
                    ]
                ).encode("utf-8")
                return websockets.Response(
                    200,
                    "OK",
                    websockets.Headers([("Content-Type", "application/json")]),
                    body,
                )
            return None

        async def handler(ws):
            async for raw in ws:
                msg = json.loads(raw)
                expr = msg.get("params", {}).get("expression", "")
                self.received_expressions.append(expr)
                reply = {
                    "id": msg["id"],
                    "result": {
                        "result": {
                            "type": "object",
                            "value": {
                                "username_filled": True,
                                "password_filled": True,
                                "submitted": False,
                                "url": self.page_url,
                            },
                        }
                    },
                }
                await ws.send(json.dumps(reply))

        async with websockets.serve(
            handler, "127.0.0.1", 0, process_request=process_request
        ) as server:
            self.port = server.sockets[0].getsockname()[1]
            self._ready.set()
            await self._stop.wait()

    def stop(self) -> None:
        if self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._thread is not None:
            self._thread.join(timeout=3)
        self._loop.close()


class VaultOwnerRouteTests(unittest.TestCase):
    def test_requires_owner_auth_and_csrf_header(self):
        with service() as client:
            self.assertEqual(client.get("/api/owner/vault").status_code, 401)
            self.assertEqual(
                client.post(
                    "/api/owner/vault",
                    json={
                        "kind": "secret",
                        "label": "Test",
                        "key_name": "K",
                        "secret": "val",
                    },
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/owner/vault",
                    json={
                        "kind": "secret",
                        "label": "Test",
                        "key_name": "K",
                        "secret": "val",
                    },
                    headers=CHANGE,
                ).status_code,
                401,
            )
            self.assertEqual(
                client.delete("/api/owner/vault/0123456789abcdef").status_code, 403
            )
            self.assertEqual(
                client.delete(
                    "/api/owner/vault/0123456789abcdef", headers=CHANGE
                ).status_code,
                401,
            )
            self.assertEqual(
                client.post("/api/owner/vault/0123456789abcdef/verify").status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/owner/vault/0123456789abcdef/verify", headers=CHANGE
                ).status_code,
                401,
            )

            sign_in_owner(client)
            self.assertEqual(
                client.post(
                    "/api/owner/vault",
                    json={
                        "kind": "secret",
                        "label": "Test",
                        "key_name": "K",
                        "secret": "val",
                    },
                ).status_code,
                403,
            )
            self.assertEqual(
                client.delete("/api/owner/vault/0123456789abcdef").status_code, 403
            )
            self.assertEqual(
                client.post("/api/owner/vault/0123456789abcdef/verify").status_code,
                403,
            )

    def test_create_list_verify_delete_and_ciphertext_at_rest(self):
        login_secret = "Boilermaker-Ultra-Secret-Pass-987!"
        api_secret = "sk-live-unique-token-xyz-54321"
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "devices.json"
            with service(f"file:{store_path}") as client:
                sign_in_owner(client)

                empty = client.get("/api/owner/vault")
                self.assertEqual(empty.status_code, 200)
                self.assertEqual(empty.json(), {"items": []})
                self.assertIn("no-store", empty.headers.get("cache-control", ""))

                with self.assertLogs("slate.vault", level="INFO") as logs:
                    created_login = client.post(
                        "/api/owner/vault",
                        json={
                            "kind": "login",
                            "label": "Purdue Brightspace",
                            "site": "purdue.brightspace.com",
                            "username": "snambiar@purdue.edu",
                            "secret": login_secret,
                        },
                        headers=CHANGE,
                    )
                    created_secret = client.post(
                        "/api/owner/vault",
                        json={
                            "kind": "secret",
                            "label": "OpenAI Key",
                            "key_name": "OPENAI_PERSONAL_KEY",
                            "notes": "Personal billing",
                            "secret": api_secret,
                        },
                        headers=CHANGE,
                    )

                self.assertEqual(created_login.status_code, 201)
                self.assertEqual(created_secret.status_code, 201)
                self.assertNotIn(login_secret, created_login.text)
                self.assertNotIn(api_secret, created_secret.text)
                joined_logs = "\n".join(logs.output)
                self.assertNotIn(login_secret, joined_logs)
                self.assertNotIn(api_secret, joined_logs)

                login_meta = created_login.json()
                secret_meta = created_secret.json()
                self.assertEqual(login_meta["kind"], "login")
                self.assertEqual(login_meta["label"], "Purdue Brightspace")
                self.assertEqual(login_meta["site"], "purdue.brightspace.com")
                self.assertEqual(login_meta["username"], "snambiar@purdue.edu")
                self.assertEqual(login_meta["masked_preview"], MASKED_PREVIEW)
                self.assertNotIn("ciphertext", login_meta)
                self.assertNotIn("secret", login_meta)

                self.assertEqual(secret_meta["kind"], "secret")
                self.assertEqual(secret_meta["key_name"], "OPENAI_PERSONAL_KEY")
                self.assertEqual(secret_meta["notes"], "Personal billing")
                self.assertEqual(secret_meta["masked_preview"], MASKED_PREVIEW)

                raw_disk = store_path.read_text(encoding="utf-8")
                self.assertNotIn(login_secret, raw_disk)
                self.assertNotIn(api_secret, raw_disk)
                disk_data = json.loads(raw_disk)
                self.assertIn(f"vault:{login_meta['id']}", disk_data)
                self.assertIn("ciphertext", disk_data[f"vault:{login_meta['id']}"])

                listed = client.get("/api/owner/vault")
                self.assertEqual(listed.status_code, 200)
                self.assertNotIn(login_secret, listed.text)
                self.assertNotIn(api_secret, listed.text)
                self.assertNotIn("ciphertext", listed.text)
                items = listed.json()["items"]
                self.assertEqual(len(items), 2)
                self.assertEqual(
                    {item["id"] for item in items},
                    {login_meta["id"], secret_meta["id"]},
                )

                verified_login = client.post(
                    f"/api/owner/vault/{login_meta['id']}/verify", headers=CHANGE
                )
                self.assertEqual(verified_login.status_code, 200)
                self.assertEqual(
                    verified_login.json(), {"ok": True, "length": len(login_secret)}
                )
                self.assertNotIn(login_secret, verified_login.text)

                verified_secret = client.post(
                    f"/api/owner/vault/{secret_meta['id']}/verify", headers=CHANGE
                )
                self.assertEqual(verified_secret.status_code, 200)
                self.assertEqual(
                    verified_secret.json(), {"ok": True, "length": len(api_secret)}
                )
                self.assertNotIn(api_secret, verified_secret.text)

                deleted = client.delete(
                    f"/api/owner/vault/{login_meta['id']}", headers=CHANGE
                )
                self.assertEqual(deleted.status_code, 204)

                disk_after_delete = json.loads(store_path.read_text(encoding="utf-8"))
                self.assertNotIn(
                    "ciphertext", disk_after_delete[f"vault:{login_meta['id']}"]
                )

                deleted_again = client.delete(
                    f"/api/owner/vault/{login_meta['id']}", headers=CHANGE
                )
                self.assertEqual(deleted_again.status_code, 404)

                verify_deleted = client.post(
                    f"/api/owner/vault/{login_meta['id']}/verify", headers=CHANGE
                )
                self.assertEqual(verify_deleted.status_code, 404)

                after = client.get("/api/owner/vault").json()["items"]
                self.assertEqual([item["id"] for item in after], [secret_meta["id"]])

    def test_missing_encryption_key_fails_closed(self):
        with service(
            extra_env={"SLATE_OWNER_KEY": "", "SLATE_VAULT_KEY": ""}
        ) as client:
            sign_in_owner(client)
            response = client.post(
                "/api/owner/vault",
                json={
                    "kind": "secret",
                    "label": "Key",
                    "key_name": "K",
                    "secret": "top-secret-value",
                },
                headers=CHANGE,
            )
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("top-secret-value", response.text)

    def test_validation_errors_never_echo_secret(self):
        with service() as client:
            sign_in_owner(client)
            secret_val = "do-not-echo-this-secret-999"
            bad = client.post(
                "/api/owner/vault",
                json={
                    "kind": "login",
                    "label": "Missing site",
                    "site": "   ",
                    "username": "user@example.com",
                    "secret": secret_val,
                },
                headers=CHANGE,
            )
            self.assertEqual(bad.status_code, 400)
            self.assertNotIn(secret_val, bad.text)

            too_long = "x" * 5000
            bad_len = client.post(
                "/api/owner/vault",
                json={
                    "kind": "secret",
                    "label": "Huge",
                    "key_name": "BIG",
                    "secret": too_long,
                },
                headers=CHANGE,
            )
            self.assertEqual(bad_len.status_code, 400)
            self.assertNotIn(too_long, bad_len.text)

    def test_vault_key_precedence_and_wrong_key_verify_returns_422(self):
        with service(extra_env={"SLATE_VAULT_KEY": "dedicated-vault-key-1"}) as client:
            sign_in_owner(client)
            created = client.post(
                "/api/owner/vault",
                json={
                    "kind": "secret",
                    "label": "Rotated Key",
                    "key_name": "ROTATED",
                    "secret": "rotated-secret-value",
                },
                headers=CHANGE,
            ).json()
            ok = client.post(f"/api/owner/vault/{created['id']}/verify", headers=CHANGE)
            self.assertEqual(ok.status_code, 200)
            with patch.dict(os.environ, {"SLATE_VAULT_KEY": "different-vault-key-2"}):
                bad = client.post(
                    f"/api/owner/vault/{created['id']}/verify", headers=CHANGE
                )
                self.assertEqual(bad.status_code, 422)
                self.assertNotIn("rotated-secret-value", bad.text)


class VaultAgentRouteTests(unittest.TestCase):
    def test_agent_routes_reject_missing_and_bad_auth(self):
        with service() as client:
            self.assertEqual(client.get("/api/vault/items").status_code, 401)
            self.assertEqual(
                client.get(
                    "/api/vault/items", headers={"Authorization": "Bearer wrong"}
                ).status_code,
                401,
            )
            self.assertEqual(
                client.post("/api/vault/items/0123456789abcdef/resolve").status_code,
                401,
            )
            self.assertEqual(
                client.post(
                    "/api/vault/items/0123456789abcdef/resolve",
                    headers={"Authorization": "Bearer wrong"},
                ).status_code,
                401,
            )
            self.assertEqual(
                client.post(
                    "/api/vault/items/0123456789abcdef/fill",
                    json={},
                ).status_code,
                401,
            )
            self.assertEqual(
                client.post(
                    "/api/vault/items/0123456789abcdef/fill",
                    json={},
                    headers={"Authorization": "Bearer wrong"},
                ).status_code,
                401,
            )

    def test_agent_list_and_resolve_with_scope_and_no_secret_logs(self):
        secret_value = "ghp_super_secret_token_do_not_log_123"
        with service() as client:
            sign_in_owner(client)
            created = client.post(
                "/api/owner/vault",
                json={
                    "kind": "secret",
                    "label": "GitHub Token",
                    "key_name": "GITHUB_TOKEN",
                    "notes": "Read only",
                    "secret": secret_value,
                },
                headers=CHANGE,
            ).json()

            scope = open_turn_scope(client)
            auth = {"Authorization": f"Bearer {scope}"}

            listed = client.get("/api/vault/items", headers=auth)
            self.assertEqual(listed.status_code, 200)
            self.assertNotIn(secret_value, listed.text)
            items = listed.json()["items"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], created["id"])
            self.assertEqual(items[0]["key_name"], "GITHUB_TOKEN")

            with self.assertLogs("slate.vault", level=logging.INFO) as logs:
                resolved = client.post(
                    f"/api/vault/items/{created['id']}/resolve", headers=auth
                )
            self.assertEqual(resolved.status_code, 200)
            payload = resolved.json()
            self.assertEqual(payload["kind"], "secret")
            self.assertEqual(payload["key_name"], "GITHUB_TOKEN")
            self.assertEqual(payload["value"], secret_value)
            self.assertNotIn(secret_value, "\n".join(logs.output))

            agent_listed = client.get(
                "/api/vault/items", headers={"Authorization": f"Bearer {AGENT_KEY}"}
            )
            self.assertEqual(agent_listed.status_code, 200)

    def test_password_blind_browser_fill_checks_host_and_hides_password(self):
        password = "Brightspace-Live-Password-42!"
        cdp = FakeCdpServer("https://purdue.brightspace.com/d2l/login")
        cdp_url = cdp.start()
        try:
            with service(extra_env={"SLATE_BROWSER_CDP_URL": cdp_url}) as client:
                sign_in_owner(client)
                login = client.post(
                    "/api/owner/vault",
                    json={
                        "kind": "login",
                        "label": "Purdue Brightspace",
                        "site": "purdue.brightspace.com",
                        "username": "snambiar@purdue.edu",
                        "secret": password,
                    },
                    headers=CHANGE,
                ).json()
                other_site = client.post(
                    "/api/owner/vault",
                    json={
                        "kind": "login",
                        "label": "Bank",
                        "site": "chase.com",
                        "username": "me",
                        "secret": "bank-pass-999",
                    },
                    headers=CHANGE,
                ).json()

                scope = open_turn_scope(client)
                auth = {"Authorization": f"Bearer {scope}"}

                mismatch = client.post(
                    f"/api/vault/items/{other_site['id']}/fill",
                    json={},
                    headers=auth,
                )
                self.assertEqual(mismatch.status_code, 409)
                self.assertNotIn("bank-pass-999", mismatch.text)
                self.assertEqual(cdp.received_expressions, [])

                with self.assertLogs("slate.vault", level=logging.INFO) as logs:
                    filled = client.post(
                        f"/api/vault/items/{login['id']}/fill",
                        json={},
                        headers=auth,
                    )

                self.assertEqual(filled.status_code, 200)
                body = filled.json()
                self.assertTrue(body["filled"])
                self.assertTrue(body["username_filled"])
                self.assertTrue(body["password_filled"])
                self.assertNotIn(password, filled.text)
                self.assertNotIn(password, "\n".join(logs.output))
                self.assertEqual(len(cdp.received_expressions), 1)
                self.assertIn(password, cdp.received_expressions[0])
        finally:
            cdp.stop()

    def test_site_host_matching_rules(self):
        self.assertTrue(
            site_matches_url(
                "purdue.brightspace.com", "https://purdue.brightspace.com/d2l/login"
            )
        )
        self.assertTrue(
            site_matches_url("brightspace.com", "https://purdue.brightspace.com/login")
        )
        self.assertTrue(
            site_matches_url(
                "https://www.github.com/login", "https://github.com/session"
            )
        )
        self.assertFalse(
            site_matches_url("github.com", "https://evil-github.com/login")
        )
        self.assertFalse(
            site_matches_url("purdue.brightspace.com", "https://evil.example/login")
        )

    def test_mcp_server_exposes_vault_tools(self):
        server = build_server(mode="monty")
        tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
        self.assertIn("list_vault", tools)
        self.assertIn("fill_vault_login", tools)
        self.assertIn("get_vault_secret", tools)
        self.assertIn("never", tools["list_vault"].description.lower())
        self.assertIn("never", tools["fill_vault_login"].description.lower())
        self.assertIn("never", tools["get_vault_secret"].description.lower())


if __name__ == "__main__":
    unittest.main()
