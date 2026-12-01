import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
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
app.include_router(health_router, prefix="/api")
app.include_router(voice_router, prefix="/api")
app.include_router(device_router, prefix="/api")
app.include_router(tasks_router, prefix="/api")
app.include_router(access_router, prefix="/api")


class WebApp(StaticFiles):
    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        path = Path(full_path)
        if path.parent.name == "assets":
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path.name == "sw.js":
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Service-Worker-Allowed"] = "/"
        else:
            response.headers["Cache-Control"] = "no-cache"
        if path.suffix == ".webmanifest":
            response.headers["Content-Type"] = (
                "application/manifest+json; charset=utf-8"
            )
        return response


web = Path(os.getenv("SLATE_WEB", Path(__file__).resolve().parents[2] / "web/dist"))
if web.is_dir():
    app.mount("/", WebApp(directory=web, html=True), name="web")
