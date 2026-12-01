import asyncio
import logging
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field, model_validator

from slate.screen.bitmaps import BitmapError, pixel_art
from slate.screen.cards import IMAGE_FRAMES, LINE_POINTS
from slate.tasks.ledger import LedgerError
from slate.tasks.routes import Body, Scoped, Service
from slate.visuals import cards as compose
from slate.visuals.market import Market, MarketError, Span, for_agent
from slate.visuals.pictures import PictureError, Pictures
from slate.visuals.sports import Sports, SportsError, standings_for_agent
from slate.visuals.sports import for_agent as match_for_agent

logger = logging.getLogger("slate.visuals.api")
router = APIRouter(tags=["visuals"])
SHOWN = "Slate shows this on its screen. Say the gist; don't read the screen aloud."
NOT_SHOWN = "This Slate's screen can't show it, so say what matters out loud."
STOCKS = 6


class Visuals:
    def __init__(
        self,
        market: Market | None = None,
        pictures: Pictures | None = None,
        sports: Sports | None = None,
    ) -> None:
        self.market = market or Market()
        self.pictures = pictures or Pictures()
        self.sports = sports or Sports(zone=compose.zone().key)

    async def close(self) -> None:
        await self.market.close()
        await self.pictures.close()
        await self.sports.close()


def visuals(request: Request) -> Visuals:
    return request.app.state.visuals


Sources = Annotated[Visuals, Depends(visuals)]


class StockRequest(Body):
    query: str = Field(min_length=1, max_length=80)
    span: Span = "day"
    style: Literal["chart", "tile"] = "chart"


class StocksRequest(Body):
    queries: list[str] = Field(min_length=1, max_length=STOCKS)
    span: Span = "day"
    title: str = Field(default="", max_length=24)


class ScoreRequest(Body):
    team: str = Field(min_length=1, max_length=80)
    when: Literal["auto", "live", "last", "next"] = "auto"
    sport: str | None = Field(default=None, max_length=40)


class ScoresRequest(Body):
    league: str = Field(min_length=1, max_length=60)
    day: date | None = None


class StandingsRequest(Body):
    league: str = Field(min_length=1, max_length=60)
    team: str = Field(default="", max_length=80)


class ChartRequest(Body):
    title: str = Field(min_length=1, max_length=60)
    values: list[float] = Field(min_length=1, max_length=LINE_POINTS[1] * 4)
    labels: list[str] = Field(default_factory=list, max_length=LINE_POINTS[1] * 4)
    style: Literal["line", "area", "bar"] = "line"
    source: str = Field(min_length=1, max_length=60)
    unit: str = Field(default="", max_length=3)
    value: str = Field(default="", max_length=12)
    highlight: int | None = Field(default=None, ge=0, le=23)

    @model_validator(mode="after")
    def matching(self) -> "ChartRequest":
        if self.labels and len(self.labels) != len(self.values):
            raise ValueError("Give one label per value, or none")
        if self.style != "bar" and len(self.values) < 2:
            raise ValueError("A line needs at least two values")
        return self


class PixelArtRequest(Body):
    title: str = Field(default="", max_length=24)
    caption: str = Field(default="", max_length=48)
    palette: dict[str, str] = Field(min_length=1, max_length=17)
    frames: list[list[str]] = Field(min_length=1, max_length=IMAGE_FRAMES)
    fps: int = Field(default=4, ge=1, le=12)


class PictureRequest(Body):
    kind: Literal["photo", "album", "map", "link"]
    query: str = Field(min_length=1, max_length=300)
    title: str = Field(default="", max_length=60)
    caption: str = Field(default="", max_length=60)


async def show(service: Service, token: str, card: dict, bitmap=None) -> bool:
    try:
        return await service.visual(token, card, bitmap)
    except LedgerError as error:
        raise HTTPException(409, str(error)) from error


def require(service: Service, token: str) -> None:
    if service.scope(token) is None:
        raise HTTPException(409, "This turn or task has ended")


def agent_facts(series) -> dict:
    return {key: value for key, value in for_agent(series).items() if key != "note"}


def outcome(shown: bool, facts: dict) -> dict:
    return {**facts, "shown": shown, "note": SHOWN if shown else NOT_SHOWN}


@router.post("/visuals/stock")
async def show_stock(
    body: StockRequest, service: Service, token: Scoped, sources: Sources
) -> dict:
    require(service, token)
    try:
        series = await sources.market.series(body.query, body.span)
    except MarketError as error:
        raise HTTPException(422, str(error)) from error
    try:
        card = (
            compose.stock_stat(series)
            if body.style == "tile"
            else compose.stock_chart(series)
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    facts = agent_facts(series)
    return outcome(await show(service, token, card), facts)


@router.post("/visuals/stocks")
async def show_stocks(
    body: StocksRequest, service: Service, token: Scoped, sources: Sources
) -> dict:
    require(service, token)
    found = await asyncio.gather(
        *(sources.market.series(query, body.span) for query in body.queries),
        return_exceptions=True,
    )
    series = [item for item in found if not isinstance(item, BaseException)]
    missing = [
        f"{query}: {item}"
        for query, item in zip(body.queries, found, strict=True)
        if isinstance(item, BaseException)
    ]
    for item in found:
        if isinstance(item, BaseException) and not isinstance(item, MarketError):
            logger.error("slate.visuals.api: a stock lookup broke: %r", item)
    if not series:
        raise HTTPException(422, "; ".join(missing) or "No prices were found")
    card = compose.watchlist(series, body.title)
    facts: dict = {"stocks": [agent_facts(s) for s in series]}
    if missing:
        facts["missing"] = missing
    return outcome(await show(service, token, card), facts)


@router.post("/visuals/chart")
async def show_chart(body: ChartRequest, service: Service, token: Scoped) -> dict:
    require(service, token)
    try:
        card = compose.plain_chart(
            body.title,
            body.values,
            body.labels,
            body.style,
            body.source,
            unit=body.unit,
            value=body.value,
            highlight=body.highlight,
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return outcome(await show(service, token, card), {"points": len(body.values)})


@router.post("/visuals/pixel_art")
async def show_pixel_art(
    body: PixelArtRequest, service: Service, token: Scoped
) -> dict:
    require(service, token)
    try:
        bitmap = pixel_art(body.frames, body.palette, body.fps)
    except BitmapError as error:
        raise HTTPException(422, str(error)) from error
    card = compose.card(
        "image",
        {
            "layout": "art",
            "title": compose.clip(body.title, 24),
            "caption": compose.clip(body.caption, 48),
            "bitmap": bitmap.meta("check"),
        },
    )
    facts = {"width": bitmap.w, "height": bitmap.h, "frames": bitmap.frames}
    return outcome(await show(service, token, card, bitmap), facts)


@router.post("/visuals/picture")
async def show_picture(
    body: PictureRequest, service: Service, token: Scoped, sources: Sources
) -> dict:
    require(service, token)
    pictures = sources.pictures
    try:
        if body.kind == "photo":
            picture = await pictures.search(body.query, body.caption)
        elif body.kind == "album":
            picture = await pictures.album(body.query)
        elif body.kind == "map":
            picture = await pictures.map(body.query)
        else:
            picture = await pictures.from_url(body.query, body.title, body.caption)
    except PictureError as error:
        raise HTTPException(422, str(error)) from error
    title = compose.clip(body.title or picture.title, 24)
    caption = compose.clip(body.caption or picture.caption, 48)
    card = compose.card(
        "image",
        {
            "layout": picture.layout,
            "title": title,
            "caption": caption,
            "source": compose.clip(picture.source, 32),
            "bitmap": picture.bitmap.meta("check"),
        },
    )
    facts = {"title": title, "caption": caption, "credit": picture.source}
    return outcome(await show(service, token, card, picture.bitmap), facts)


def without_note(facts: dict) -> dict:
    return {key: value for key, value in facts.items() if key != "note"}


@router.post("/visuals/score")
async def show_score(
    body: ScoreRequest, service: Service, token: Scoped, sources: Sources
) -> dict:
    require(service, token)
    try:
        match = await sources.sports.find(body.team, body.when, body.sport)
    except SportsError as error:
        raise HTTPException(422, str(error)) from error
    card = compose.score_card(match)
    facts = without_note(match_for_agent(match))
    facts["kickoff_local"] = compose.kickoff(match.kickoff)
    return outcome(await show(service, token, card), facts)


@router.post("/visuals/scores")
async def show_scores(
    body: ScoresRequest, service: Service, token: Scoped, sources: Sources
) -> dict:
    require(service, token)
    try:
        matches = await sources.sports.scoreboard(body.league, body.day)
    except SportsError as error:
        raise HTTPException(422, str(error)) from error
    card = compose.scores_table(matches)
    facts = {
        "matches": [without_note(match_for_agent(match)) for match in matches],
    }
    return outcome(await show(service, token, card), facts)


@router.post("/visuals/standings")
async def show_standings(
    body: StandingsRequest, service: Service, token: Scoped, sources: Sources
) -> dict:
    require(service, token)
    try:
        standings = await sources.sports.standings(body.league)
    except SportsError as error:
        raise HTTPException(422, str(error)) from error
    if not standings.rows:
        raise HTTPException(422, f"ESPN has no table for {standings.league_name}")
    card = compose.standings_table(standings, body.team)
    facts = without_note(standings_for_agent(standings))
    return outcome(await show(service, token, card), facts)
