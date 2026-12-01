import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from slate.agent import create_agent, create_task_agent
from slate.device import router as device_router
from slate.health import router as health_router
from slate.tasks.routes import router as tasks_router
from slate.tasks.service import Tasks
from slate.tasks.store import open_store
from slate.voice.client import speak_stream, speech_backends
from slate.voice.routes import router as voice_router
from slate.voice.session import VoiceSessions
from slate.warm import HERMES_INSTRUCTIONS, Backend, Keeper
from slate.warm_routes import router as warm_router

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.tasks = Tasks.from_store(open_store(), create_task_agent)
    await app.state.tasks.start()
    app.state.voice = VoiceSessions(app.state.tasks)
    app.state.warm = Keeper(
        app.state.tasks.ledger.store,
        lambda: [Backend(name, service) for name, service in speech_backends().items()],
        lambda: create_agent(instructions=HERMES_INSTRUCTIONS),
        speak_stream,
    )
    await app.state.warm.start()
    yield
    await app.state.warm.close()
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
app.include_router(warm_router, prefix="/api")
