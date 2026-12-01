import logging
import mimetypes
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from slate.access.devices import Devices
from slate.access.eduroam import Directory
from slate.access.routes import router as access_router
from slate.agent import create_task_agent
from slate.device import router as device_router
from slate.health import router as health_router
from slate.tasks.routes import router as tasks_router
from slate.tasks.service import Tasks
from slate.tasks.store import open_store
from slate.voice.routes import router as voice_router
from slate.voice.session import VoiceSessions

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

IMMUTABLE_DIRS = {"assets", "fonts", "icons"}
MIME_OVERRIDES = {
    ".woff2": "font/woff2",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".html": "text/html; charset=utf-8",
}
PRELOAD_SCRIPTS = re.compile(r'<script[^>]+type="module"[^>]+src="([^"]+)"')


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.tasks = Tasks.from_store(open_store(), create_task_agent)
    await app.state.tasks.start()
    app.state.voice = VoiceSessions(app.state.tasks)
    app.state.devices = Devices.from_environment()
    app.state.eduroam = Directory()
    yield
    await app.state.voice.close()
    await app.state.tasks.close()


app = FastAPI(
    title="Slate",
    version="0.1.0",
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
    redoc_url=None,
    lifespan=lifespan,
)
app.add_middleware(GZipMiddleware, minimum_size=512)
app.include_router(health_router, prefix="/api")
app.include_router(voice_router, prefix="/api")
app.include_router(device_router, prefix="/api")
app.include_router(tasks_router, prefix="/api")
app.include_router(access_router, prefix="/api")


def accepted_encoding(scope: dict) -> str:
    for name, value in scope.get("headers", ()):
        if name.lower() == b"accept-encoding":
            return value.decode("latin-1").lower()
    return ""


def parse_preload_links(html_path: Path) -> str:
    links = [
        "</fonts/InterTight-500.woff2>; rel=preload; as=font; type=font/woff2; crossorigin",
        "</fonts/InterTight-400.woff2>; rel=preload; as=font; type=font/woff2; crossorigin",
        "</fonts/FragmentMono-400.woff2>; rel=preload; as=font; type=font/woff2; crossorigin",
    ]
    if html_path.is_file():
        html = html_path.read_text(encoding="utf-8", errors="ignore")
        for script in PRELOAD_SCRIPTS.findall(html):
            links.append(f"<{script}>; rel=preload; as=script; crossorigin")
    return ", ".join(links)


class WebApp(StaticFiles):
    def __init__(self, directory: Path, html: bool = True) -> None:
        super().__init__(directory=directory, html=html)
        self.root = Path(directory)
        self.preload_header = parse_preload_links(self.root / "index.html")

    def file_response(self, full_path, stat_result, scope, status_code=200):
        path = Path(full_path)
        if path.suffix in (".br", ".gz"):
            return super().file_response(full_path, stat_result, scope, status_code)
        encoding = None
        serving = path
        if status_code == 200:
            accepted = accepted_encoding(scope)
            if "br" in accepted and Path(f"{full_path}.br").is_file():
                encoding = "br"
                serving = Path(f"{full_path}.br")
            elif "gzip" in accepted and Path(f"{full_path}.gz").is_file():
                encoding = "gzip"
                serving = Path(f"{full_path}.gz")
        media_type = (
            MIME_OVERRIDES.get(path.suffix) or mimetypes.guess_type(str(path))[0]
        )
        if encoding is not None:
            response = FileResponse(
                serving,
                status_code=status_code,
                stat_result=serving.stat(),
                method=scope["method"],
                media_type=media_type,
            )
            response.headers["Content-Encoding"] = encoding
            response.headers["Vary"] = "Accept-Encoding"
        else:
            response = super().file_response(full_path, stat_result, scope, status_code)
            if media_type:
                response.headers["Content-Type"] = media_type
            if Path(f"{full_path}.br").is_file() or Path(f"{full_path}.gz").is_file():
                response.headers["Vary"] = "Accept-Encoding"
        if path.parent.name in IMMUTABLE_DIRS:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path.name == "sw.js":
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Service-Worker-Allowed"] = "/"
        else:
            response.headers["Cache-Control"] = "no-cache"
        if path.name == "index.html" and self.preload_header:
            response.headers["Link"] = self.preload_header
        return response


web = Path(os.getenv("SLATE_WEB", Path(__file__).resolve().parents[2] / "web/dist"))
if web.is_dir():
    app.mount("/", WebApp(directory=web, html=True), name="web")
