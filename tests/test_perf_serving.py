import gzip
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from slate.app import WebApp


class WebAppPerfServingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "assets").mkdir()
        (root / "fonts").mkdir()
        (root / "icons").mkdir()

        html = '<!doctype html><html><head><script type="module" src="/assets/app-123.js"></script></head><body>ok</body></html>'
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

    def test_fonts_icons_and_sw_headers(self) -> None:
        font = self.client.get("/fonts/InterTight-500.woff2")
        self.assertEqual(font.status_code, 200)
        self.assertEqual(font.headers.get("content-type"), "font/woff2")
        self.assertEqual(
            font.headers.get("cache-control"), "public, max-age=31536000, immutable"
        )

        icon = self.client.get("/icons/favicon.svg")
        self.assertEqual(icon.status_code, 200)
        self.assertEqual(
            icon.headers.get("cache-control"), "public, max-age=31536000, immutable"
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


if __name__ == "__main__":
    unittest.main()
