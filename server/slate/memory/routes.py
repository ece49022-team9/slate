import asyncio
import hmac
import os
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from slate.access.routes import Owner, Registry, publish_event, require_owner
from slate.agent.runtime import PROFILE
from slate.memory.dream import run_dream
from slate.memory.drive import (
    MemoryDrive,
    MemoryError,
    RevisionConflictError,
    default_drive_path,
)

router = APIRouter(tags=["memory"])


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SaveNote(Body):
    content: str = Field(max_length=100_000)
    expected_revision: str | None = Field(default=None, max_length=64)


class DreamRequest(Body):
    since_iso: str | None = Field(default=None, max_length=64)
    stale_days: int = Field(default=14, ge=1, le=3650)
    use_llm: bool = True


def get_drive(request: Request) -> MemoryDrive:
    drive = getattr(request.app.state, "memory", None)
    if drive is None:
        drive = MemoryDrive(default_drive_path())
        request.app.state.memory = drive
    return drive


Drive = Annotated[MemoryDrive, Depends(get_drive)]


def failed(error: MemoryError) -> HTTPException:
    return HTTPException(error.status, str(error))


def _operator_authorized(request: Request) -> bool:
    expected = os.environ.get("SLATE_OWNER_KEY", "")
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    return bool(
        expected
        and scheme.lower() == "bearer"
        and hmac.compare_digest(key.encode(), expected.encode())
    )


async def require_owner_or_operator(request: Request, registry: Registry) -> None:
    if _operator_authorized(request):
        return
    await require_owner(request, registry)


OwnerOrOperator = Depends(require_owner_or_operator)


def _state_db_path() -> Path | None:
    hermes_home = Path(os.environ.get("SLATE_HERMES_HOME", PROFILE))
    candidate = hermes_home / "state.db"
    return candidate if candidate.is_file() else None


@router.get("/memory", dependencies=[Owner])
async def memory_overview(drive: Drive) -> dict:
    def load() -> dict:
        notes = drive.list_notes()
        dreams = drive.list_dreams()
        rev = drive.revision()
        index = drive.read_index()
        topic_notes = [n for n in notes if not n["is_index"]]
        entry_count = sum(int(n["entry_count"]) for n in notes)
        return {
            "revision": rev,
            "index": index,
            "notes": notes,
            "dreams": dreams,
            "stats": {
                "note_count": len(topic_notes),
                "entry_count": entry_count,
                "dream_count": len(dreams),
                "last_dream_at": dreams[0]["at"] if dreams else None,
            },
        }

    return await asyncio.to_thread(load)


@router.get("/memory/notes/{topic:path}", dependencies=[Owner])
async def read_memory_note(topic: str, drive: Drive) -> dict:
    try:
        return await asyncio.to_thread(drive.read_note, topic, record_usage=False)
    except MemoryError as error:
        raise failed(error) from error


@router.put("/memory/notes/{topic:path}", dependencies=[Owner])
async def save_memory_note(
    topic: str, body: SaveNote, request: Request, drive: Drive
) -> dict:
    try:
        await asyncio.to_thread(
            drive.write_note,
            topic,
            body.content,
            expected_revision=body.expected_revision,
        )
        updated = await asyncio.to_thread(drive.read_note, topic, record_usage=False)
    except RevisionConflictError as error:
        raise HTTPException(409, str(error)) from error
    except MemoryError as error:
        raise failed(error) from error
    publish_event(request, {"type": "memory"})
    return updated


@router.delete(
    "/memory/notes/{topic:path}",
    status_code=204,
    response_class=Response,
    dependencies=[Owner],
)
async def delete_memory_note(
    topic: str,
    request: Request,
    drive: Drive,
    expected_revision: str | None = None,
) -> Response:
    try:
        await asyncio.to_thread(
            drive.delete_note,
            topic,
            expected_revision=expected_revision,
        )
    except RevisionConflictError as error:
        raise HTTPException(409, str(error)) from error
    except MemoryError as error:
        raise failed(error) from error
    publish_event(request, {"type": "memory"})
    return Response(status_code=204)


@router.get("/memory/dreams", dependencies=[Owner])
async def list_memory_dreams(drive: Drive) -> dict:
    dreams = await asyncio.to_thread(drive.list_dreams)
    return {"dreams": dreams}


@router.post("/memory/dream", dependencies=[OwnerOrOperator])
async def trigger_memory_dream(
    request: Request,
    drive: Drive,
    body: DreamRequest | None = None,
) -> dict:
    options = body or DreamRequest()
    try:
        run = await asyncio.to_thread(
            run_dream,
            drive,
            since_iso=options.since_iso,
            state_db=_state_db_path(),
            stale_days=options.stale_days,
            use_llm=options.use_llm,
        )
    except MemoryError as error:
        raise failed(error) from error
    publish_event(request, {"type": "memory"})
    return run


@router.post("/memory/dreams/{dream_id}/revert", dependencies=[Owner])
async def revert_memory_dream(dream_id: str, request: Request, drive: Drive) -> dict:
    try:
        reverted = await asyncio.to_thread(drive.revert_dream, dream_id)
    except MemoryError as error:
        raise failed(error) from error
    publish_event(request, {"type": "memory"})
    return reverted
