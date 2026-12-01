import asyncio
import gzip
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from slate.app import WebApp
from slate.app import app as slate_app


class WebAppPerfServingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "assets").mkdir()
        (root / "fonts").mkdir()
        (root / "icons").mkdir()

        html = (
            "<!doctype html><html><head>"
            '<script type="module" src="/assets/app-123.js"></script>'
            "</head><body>ok</body></html>"
        )
        js = "console.log('slate');" * 40
        (root / "index.html").write_text(html, encoding="utf-8")
        (root / "index.html.gz").write_bytes(gzip.compress(html.encode()))
        (root / "index.html.br").write_bytes(b"fake-br-html")
        (root / "assets/app-123.js").write_text(js, encoding="utf-8")
        (root / "assets/app-123.js.gz").write_bytes(gzip.compress(js.encode()))
        (root / "assets/app-123.js.br").write_bytes(b"fake-br-js")
        (root / "fonts/InterTight-500.woff2").write_bytes(b"wOF2fontdata")
        (root / "icons/favicon.svg").write_text("<svg></svg>", encoding="utf-8")
        (root / "sw.js").write_text(
            "self.addEventListener('fetch', () => {});", encoding="utf-8"
        )

        app = FastAPI()
        app.mount("/", WebApp(directory=root, html=True), name="web")
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_prefers_brotli_then_gzip_then_identity(self) -> None:
        br = self.client.get(
            "/assets/app-123.js", headers={"Accept-Encoding": "gzip, br"}
        )
        self.assertEqual(br.status_code, 200)
        self.assertEqual(br.headers.get("content-encoding"), "br")
        self.assertEqual(br.headers.get("vary"), "Accept-Encoding")
        self.assertEqual(
            br.headers.get("cache-control"), "public, max-age=31536000, immutable"
        )
        self.assertIn("text/javascript", br.headers.get("content-type", ""))

        gz = self.client.get("/assets/app-123.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(gz.status_code, 200)
        self.assertEqual(gz.headers.get("content-encoding"), "gzip")
        self.assertIn("console.log('slate')", gz.text)

        raw = self.client.get(
            "/assets/app-123.js", headers={"Accept-Encoding": "identity"}
        )
        self.assertEqual(raw.status_code, 200)
        self.assertIsNone(raw.headers.get("content-encoding"))
        self.assertEqual(raw.headers.get("vary"), "Accept-Encoding")

        reject_br = self.client.get(
            "/assets/app-123.js", headers={"Accept-Encoding": "gzip, br;q=0"}
        )
        self.assertEqual(reject_br.status_code, 200)
        self.assertEqual(reject_br.headers.get("content-encoding"), "gzip")

        reject_all = self.client.get(
            "/assets/app-123.js", headers={"Accept-Encoding": "br;q=0, gzip;q=0"}
        )
        self.assertEqual(reject_all.status_code, 200)
        self.assertIsNone(reject_all.headers.get("content-encoding"))

    def test_fonts_icons_and_sw_headers(self) -> None:
        font = self.client.get("/fonts/InterTight-500.woff2")
        self.assertEqual(font.status_code, 200)
        self.assertEqual(font.headers.get("content-type"), "font/woff2")
        self.assertEqual(
            font.headers.get("cache-control"),
            "public, max-age=86400, stale-while-revalidate=604800",
        )

        icon = self.client.get("/icons/favicon.svg")
        self.assertEqual(icon.status_code, 200)
        self.assertEqual(
            icon.headers.get("cache-control"),
            "public, max-age=86400, stale-while-revalidate=604800",
        )

        sw = self.client.get("/sw.js")
        self.assertEqual(sw.status_code, 200)
        self.assertEqual(
            sw.headers.get("cache-control"), "no-cache, no-store, must-revalidate"
        )
        self.assertEqual(sw.headers.get("service-worker-allowed"), "/")

    def test_root_sets_preload_link_header(self) -> None:
        res = self.client.get("/", headers={"Accept-Encoding": "identity"})
        self.assertEqual(res.status_code, 200)
        link = res.headers.get("link", "")
        self.assertIn("/fonts/InterTight-500.woff2", link)
        self.assertIn("/assets/app-123.js", link)

    def test_bootstrap_endpoint_returns_auth_origin_and_devices(self) -> None:
        with patch.dict(
            os.environ,
            {"SLATE_DEVICES": "memory", "SLATE_PUBLIC_URL": "https://slate.test"},
        ):
            with TestClient(slate_app, base_url="https://slate.test") as client:
                out = client.get("/api/bootstrap")
                self.assertEqual(out.status_code, 200)
                self.assertEqual(out.json(), {"signed_in": False})
                self.assertEqual(out.headers.get("cache-control"), "private, no-store")

                invite = asyncio.run(slate_app.state.devices.invite())
                signed = client.post(
                    "/api/owner/session",
                    json={"invite": invite},
                    headers={"X-Slate-Request": "1"},
                )
                self.assertEqual(signed.status_code, 204)

                boot = client.get("/api/bootstrap")
                self.assertEqual(boot.status_code, 200)
                data = boot.json()
                self.assertTrue(data["signed_in"])
                self.assertEqual(data["origin"], "https://slate.test")
                self.assertEqual(data["devices"], [])

                page = client.get("/", headers={"Accept-Encoding": "gzip"})
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.headers.get("cache-control"), "no-cache")
                self.assertEqual(page.headers.get("content-encoding"), "gzip")
                self.assertIn("window.__sb=fetch('/api/bootstrap'", page.text)


if __name__ == "__main__":
    unittest.main()
