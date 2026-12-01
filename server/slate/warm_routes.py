from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from slate.voice.routes import require_device
from slate.warm import DEFAULT_HOURS, LONGEST_HOURS

router = APIRouter(tags=["warm"])


class WarmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool
    hours: float = Field(default=DEFAULT_HOURS, gt=0, le=LONGEST_HOURS)


@router.get("/warm")
async def warm_status(request: Request) -> dict:
    await require_device(request)
    return request.app.state.warm.status()


@router.post("/warm")
async def warm_switch(body: WarmRequest, request: Request) -> dict:
    await require_device(request)
    keeper = request.app.state.warm
    if body.on:
        return await keeper.turn_on(body.hours)
    return await keeper.turn_off()
