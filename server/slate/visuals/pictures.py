import asyncio
import io
import ipaddress
import logging
import math
import re
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageOps

from slate.screen.bitmaps import Bitmap, BitmapError, photo
from slate.screen.cards import IMAGE_H, IMAGE_W
from slate.visuals.cards import ascii_only
from slate.weather import GEOCODE, WeatherError, choose_place

logger = logging.getLogger("slate.visuals.pictures")
USER_AGENT = "SlateDevice/1.0 (+https://github.com/ece49022-team9/slate)"
COMMONS = "https://commons.wikimedia.org/w/api.php"
ITUNES = "https://itunes.apple.com/search"
TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
PICTURE_BYTES = 8 * 1024 * 1024
REDIRECTS = 3
TILE = 256
MAP_ZOOM = 14
NOMINATIM = "https://nominatim.openstreetmap.org/search"
ZOOMS = ((4, 4), (8, 6), (12, 8), (16, 12), (20, 14), (25, 15))
TAGS = re.compile(r"<[^>]+>")


class PictureError(Exception):
    pass


@dataclass
class Picture:
    bitmap: Bitmap
    title: str
    caption: str
    source: str
    layout: str = "photo"


def public_address(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            return False
    return bool(infos)


def plain(text: str) -> str:
    return " ".join(ascii_only(TAGS.sub("", text or "")).split())


def tile_of(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    n = 2**zoom
    x = (lon + 180.0) / 360.0 * n
    y = (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n
    return x, y


def zoom_for(rank: int) -> int:
    for limit, zoom in ZOOMS:
        if rank <= limit:
            return zoom
    return 16


def night(image: Image.Image) -> Image.Image:
    inverted = ImageOps.invert(image.convert("RGB"))
    hue, saturation, value = inverted.convert("HSV").split()
    hue = hue.point(lambda h: (h + 128) % 256)
    turned = Image.merge("HSV", (hue, saturation, value)).convert("RGB")
    return ImageEnhance.Brightness(turned).enhance(0.85)


def pin(image: Image.Image, x: int, y: int) -> None:
    draw = ImageDraw.Draw(image)
    draw.ellipse((x - 10, y - 10, x + 10, y + 10), fill=(47, 211, 232))
    draw.ellipse((x - 7, y - 7, x + 7, y + 7), fill=(18, 22, 29))
    draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill=(47, 211, 232))


class Pictures:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self.client = client or httpx.AsyncClient(
            timeout=10, headers={"User-Agent": USER_AGENT}
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def json(self, url: str, params: dict) -> dict:
        try:
            response = await self.client.get(url, params=params)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as error:
            logger.warning("slate.visuals.pictures: %s failed: %r", url, error)
            raise PictureError("The picture service didn't answer") from error

    async def fetch(self, url: str) -> bytes:
        for _ in range(REDIRECTS + 1):
            parts = urlparse(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise PictureError("Slate only opens http and https picture links")
            if not await asyncio.to_thread(public_address, parts.hostname):
                logger.warning("slate.visuals.pictures: refused %s", parts.hostname)
                raise PictureError("That link doesn't point to a public website")
            try:
                async with self.client.stream("GET", url) as response:
                    if response.is_redirect:
                        url = urljoin(url, response.headers.get("location", ""))
                        continue
                    response.raise_for_status()
                    kind = response.headers.get("content-type", "")
                    if not kind.startswith("image/"):
                        raise PictureError("That link is not a picture")
                    data = bytearray()
                    async for part in response.aiter_bytes():
                        data += part
                        if len(data) > PICTURE_BYTES:
                            raise PictureError("That picture is over 8 MB")
                    return bytes(data)
            except httpx.HTTPError as error:
                logger.warning(
                    "slate.visuals.pictures: fetch %s failed: %r", url, error
                )
                raise PictureError("The picture didn't download") from error
        raise PictureError("That link redirects too many times")

    async def from_url(self, url: str, title: str, caption: str) -> Picture:
        data = await self.fetch(url)
        host = urlparse(url).hostname or ""
        bitmap = await asyncio.to_thread(self.encode, data)
        return Picture(bitmap, title, caption, plain(host.removeprefix("www.")))

    def encode(self, data: bytes) -> Bitmap:
        try:
            return photo(data)
        except BitmapError as error:
            raise PictureError(str(error)) from error

    async def search(self, query: str, caption: str = "") -> Picture:
        found = await self.json(
            COMMONS,
            {
                "action": "query",
                "format": "json",
                "generator": "search",
                "gsrsearch": f"filetype:bitmap {query}",
                "gsrnamespace": 6,
                "gsrlimit": 8,
                "prop": "imageinfo",
                "iiprop": "url|extmetadata|mime",
                "iiurlwidth": 640,
            },
        )
        pages = sorted(
            ((found.get("query") or {}).get("pages") or {}).values(),
            key=lambda page: page.get("index", 99),
        )
        for page in pages:
            info = (page.get("imageinfo") or [{}])[0]
            if info.get("mime") not in ("image/jpeg", "image/png", "image/webp"):
                continue
            url = info.get("thumburl") or info.get("url")
            if not url:
                continue
            meta = info.get("extmetadata") or {}
            title = plain((meta.get("ObjectName") or {}).get("value", "")) or plain(
                page.get("title", "").removeprefix("File:").rsplit(".", 1)[0]
            )
            artist = plain((meta.get("Artist") or {}).get("value", ""))
            data = await self.fetch(url)
            bitmap = await asyncio.to_thread(self.encode, data)
            credit = f"{artist}, Wikimedia Commons" if artist else "Wikimedia Commons"
            logger.info("slate.visuals.pictures: %r found %s", query, page.get("title"))
            return Picture(bitmap, title, caption, credit)
        raise PictureError(f"I couldn't find a picture of {query}")

    async def album(self, query: str) -> Picture:
        found = await self.json(
            ITUNES, {"term": query, "entity": "album", "limit": 5, "media": "music"}
        )
        for result in found.get("results") or []:
            art = result.get("artworkUrl100")
            if not art:
                continue
            data = await self.fetch(art.replace("100x100bb", "600x600bb"))
            bitmap = await asyncio.to_thread(self.encode, data)
            title = plain(result.get("collectionName", ""))
            artist = plain(result.get("artistName", ""))
            return Picture(bitmap, title, artist, "Apple Music")
        raise PictureError(f"I couldn't find album art for {query}")

    async def locate(self, place: str) -> tuple[float, float, int, str, str]:
        try:
            found = await self.json(
                NOMINATIM,
                {"q": place, "format": "jsonv2", "limit": 1, "addressdetails": 1},
            )
        except PictureError:
            found = []
        if isinstance(found, list) and found:
            spot = found[0]
            address = spot.get("address") or {}
            region = (
                address.get("city")
                or address.get("town")
                or address.get("state")
                or address.get("country")
                or ""
            )
            name = spot.get("name") or region or place
            if plain(region) == plain(name):
                region = address.get("state") or address.get("country") or ""
            return (
                float(spot["lat"]),
                float(spot["lon"]),
                zoom_for(int(spot.get("place_rank") or 16)),
                plain(name),
                plain(region),
            )
        logger.warning("slate.visuals.pictures: Nominatim found nothing for %r", place)
        try:
            found = await self.json(
                GEOCODE, {"name": place.split(",")[0], "count": 10, "format": "json"}
            )
            spot = choose_place(place, found.get("results") or [])
        except WeatherError as error:
            raise PictureError(str(error)) from error
        region = spot.get("admin1") or spot.get("country") or ""
        return (
            spot["latitude"],
            spot["longitude"],
            MAP_ZOOM,
            plain(spot.get("name", place)),
            plain(region),
        )

    async def map(self, place: str) -> Picture:
        lat, lon, zoom, name, region = await self.locate(place)
        fx, fy = tile_of(lat, lon, zoom)
        left = int(fx * TILE) - IMAGE_W // 2
        top = int(fy * TILE) - IMAGE_H // 2
        canvas = Image.new("RGB", (IMAGE_W, IMAGE_H), (18, 22, 29))
        tiles = [
            (tx, ty)
            for tx in range(left // TILE, (left + IMAGE_W) // TILE + 1)
            for ty in range(top // TILE, (top + IMAGE_H) // TILE + 1)
        ]
        images = await asyncio.gather(
            *(self.fetch(TILES.format(z=zoom, x=tx, y=ty)) for tx, ty in tiles)
        )
        for (tx, ty), data in zip(tiles, images, strict=True):
            tile = Image.open(io.BytesIO(data)).convert("RGB")
            canvas.paste(tile, (tx * TILE - left, ty * TILE - top))
        canvas = night(canvas)
        pin(canvas, IMAGE_W // 2, IMAGE_H // 2)
        buffer = io.BytesIO()
        canvas.save(buffer, "PNG")
        bitmap = await asyncio.to_thread(self.encode, buffer.getvalue())
        return Picture(bitmap, name, region, "OpenStreetMap contributors")
