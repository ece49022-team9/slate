import logging
import mimetypes
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from slate.access.devices import Devices
from slate.access.eduroam import Directory
from slate.access.events import EventBus
from slate.access.routes import router as access_router
from slate.access.vault_routes import router as vault_router
from slate.agent import create_agent, create_task_agent
from slate.browser.routes import LiveBrowser
from slate.browser.routes import router as browser_router
from slate.device import router as device_router
from slate.health import router as health_router
from slate.home import Places
from slate.memory.drive import MemoryDrive, default_drive_path
from slate.memory.routes import router as memory_router
from slate.tasks.routes import router as tasks_router
from slate.tasks.service import Tasks
from slate.tasks.store import open_audit_store, open_store
from slate.visuals.routes import Visuals
from slate.visuals.routes import router as visuals_router
from slate.voice.client import speak_stream, speech_backends
from slate.voice.routes import router as voice_router
from slate.voice.session import VoiceSessions
from slate.warm import Backend, Keeper
from slate.warm_routes import router as warm_router
from slate.weather import Weather
from slate.web_config import load_runtime_web_config

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

IMMUTABLE_DIRS = {"assets"}
STATIC_CACHE_DIRS = {"fonts", "icons"}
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
    app.state.web_config = load_runtime_web_config()
    app.state.events = EventBus()
    app.state.devices = Devices.from_environment()
    app.state.places = Places()
    app.state.memory = MemoryDrive(default_drive_path())
    app.state.tasks = Tasks.from_store(
        open_store(),
        create_task_agent,
        homes=app.state.devices.home,
        audits=open_audit_store(),
        events=app.state.events,
    )
    await app.state.tasks.start()
    app.state.weather = Weather()
    app.state.voice = VoiceSessions(
        app.state.tasks,
        events=app.state.events,
        homes=app.state.devices.home,
        weather=app.state.weather,
    )
    app.state.eduroam = Directory()
    app.state.visuals = Visuals()
    app.state.warm = Keeper(
        app.state.tasks.ledger.store,
        lambda: [Backend(name, service) for name, service in speech_backends().items()],
        create_agent,
        speak_stream,
    )
    await app.state.warm.start()
    app.state.browser = LiveBrowser(events=app.state.events)
    app.state.browser.on_hold.append(app.state.voice.show_browser_hold)
    await app.state.browser.start()
    yield
    await app.state.browser.close()
    await app.state.warm.close()
    await app.state.voice.close()
    await app.state.tasks.close()
    await app.state.weather.close()
    await app.state.places.close()
    await app.state.visuals.close()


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
app.include_router(visuals_router, prefix="/api")
app.include_router(warm_router, prefix="/api")
app.include_router(access_router, prefix="/api")
app.include_router(vault_router, prefix="/api")
app.include_router(memory_router, prefix="/api")
app.include_router(browser_router, prefix="/api")


def preferred_encoding(scope: dict, available: tuple[str, ...]) -> str | None:
    raw = ""
    for name, value in scope.get("headers", ()):
        if name.lower() == b"accept-encoding":
            raw = value.decode("latin-1").lower()
            break
    if not raw:
        return None
    weights: dict[str, float] = {}
    for item in raw.split(","):
        parts = [part.strip() for part in item.split(";") if part.strip()]
        if not parts:
            continue
        coding = parts[0]
        q = 1.0
        for param in parts[1:]:
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        weights[coding] = q
    wildcard = weights.get("*", 0.0)
    best_coding = None
    best_q = 0.0
    for coding in available:
        q = weights.get(coding, wildcard)
        if q > best_q:
            best_q = q
            best_coding = coding
    return best_coding


def parse_preload_links(html_path: Path) -> str:
    links: list[str] = []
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
            available = tuple(
                coding
                for coding, suffix in (("br", ".br"), ("gzip", ".gz"))
                if Path(f"{full_path}{suffix}").is_file()
            )
            chosen = preferred_encoding(scope, available) if available else None
            if chosen == "br":
                encoding = "br"
                serving = Path(f"{full_path}.br")
            elif chosen == "gzip":
                encoding = "gzip"
                serving = Path(f"{full_path}.gz")
        media_type = (
            MIME_OVERRIDES.get(path.suffix) or mimetypes.guess_type(str(path))[0]
        )
        if encoding is not None:
            response = super().file_response(
                str(serving), serving.stat(), scope, status_code
            )
            if media_type:
                response.headers["Content-Type"] = media_type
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
        elif path.parent.name in STATIC_CACHE_DIRS:
            response.headers["Cache-Control"] = (
                "public, max-age=86400, stale-while-revalidate=604800"
            )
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
