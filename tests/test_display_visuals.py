import sys
import unittest
import zlib
from dataclasses import replace
from pathlib import Path

import numpy as np
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from slate.screen import cards as limits
from slate.screen.bitmaps import Bitmap, BitmapError, build, pixel_art
from slate.screen.cards import verdict
from slate.screen.fixtures import BASE, SCENES
from slate.screen.host import Host, bitmap_chunks
from slate.screen.screens import RESPOND, render

sys.path.insert(0, str(Path(__file__).parent))
from test_display_cards import JSON_VALUES  # noqa: E402
from test_tft_screen import differ, field, layout_problems  # noqa: E402

HOST: Host | None = None
POINT = st.integers(0, 1000)
TONE = st.sampled_from(limits.VIZ_TONES)
ICON = st.sampled_from(limits.ICONS)
HEX = st.integers(0, 0xFFFFFF).map(lambda v: f"{v:06X}")
SETTINGS = settings(
    max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow]
)


def setUpModule() -> None:
    global HOST
    HOST = Host()


def tearDownModule() -> None:
    if HOST:
        HOST.close()


def optional(draw, key: str, strategy, out: dict) -> None:
    if draw(st.booleans()):
        out[key] = draw(strategy)


@st.composite
def ticks(draw, limit: int, text_limit: int) -> list[dict]:
    return draw(
        st.lists(
            st.fixed_dictionaries({"at": POINT, "text": field(text_limit)}),
            max_size=limit,
        )
    )


@st.composite
def charts(draw) -> dict:
    style = draw(st.sampled_from(limits.STYLES))
    low, high = limits.BAR_POINTS if style == "bar" else limits.LINE_POINTS
    count = 1 if style == "bar" else draw(st.integers(1, limits.SERIES))
    series = []
    for _ in range(count):
        entry = {"points": draw(st.lists(POINT, min_size=low, max_size=high))}
        optional(draw, "tone", TONE, entry)
        series.append(entry)
    card = {"kind": "chart", "style": style, "series": series}
    for key, limit in (("label", 24), ("value", 12), ("change", 20), ("source", 32)):
        optional(draw, key, field(limit), card)
    optional(draw, "tone", TONE, card)
    optional(draw, "icon", ICON, card)
    optional(draw, "base", POINT, card)
    optional(draw, "y", ticks(limits.Y_TICKS, 8), card)
    optional(draw, "x", ticks(limits.X_TICKS, 6), card)
    if style == "bar":
        optional(draw, "highlight", st.integers(0, 23), card)
    return card


@st.composite
def stats(draw) -> dict:
    card = {"kind": "stat", "value": draw(field(12))}
    for key, limit in (("label", 24), ("change", 20), ("sub", 32), ("source", 32)):
        optional(draw, key, field(limit), card)
    optional(draw, "tone", TONE, card)
    optional(draw, "icon", ICON, card)
    optional(draw, "spark", st.lists(POINT, min_size=2, max_size=48), card)
    return card


@st.composite
def sides(draw) -> dict:
    side = {"name": draw(field(14)), "abbr": draw(field(4))}
    optional(draw, "score", st.integers(0, 999), side)
    optional(draw, "color", HEX, side)
    return side


@st.composite
def scores(draw) -> dict:
    card = {
        "kind": "score",
        "status": draw(field(12)),
        "home": draw(sides()),
        "away": draw(sides()),
    }
    optional(draw, "league", field(24), card)
    optional(draw, "icon", ICON, card)
    optional(draw, "live", st.booleans(), card)
    optional(draw, "note", field(32), card)
    optional(draw, "source", field(32), card)
    event = st.fixed_dictionaries(
        {"side": st.sampled_from(limits.SIDES), "text": field(20)},
        optional={"kind": st.sampled_from(limits.EVENT_KINDS)},
    )
    optional(draw, "events", st.lists(event, max_size=limits.EVENTS), card)
    return card


@st.composite
def tables(draw) -> dict:
    width = draw(st.integers(1, limits.COLUMNS))
    columns = []
    for _ in range(width):
        column = {}
        optional(draw, "text", field(10), column)
        optional(draw, "align", st.sampled_from(limits.ALIGNS), column)
        columns.append(column)
    rows = []
    for _ in range(draw(st.integers(1, limits.ROWS))):
        row = {"cells": [draw(field(16)) for _ in range(width)]}
        optional(draw, "tone", TONE, row)
        optional(draw, "color", HEX, row)
        optional(draw, "mark", st.booleans(), row)
        optional(draw, "spark", st.lists(POINT, min_size=2, max_size=32), row)
        rows.append(row)
    card = {"kind": "table", "columns": columns, "rows": rows}
    optional(draw, "label", field(24), card)
    optional(draw, "icon", ICON, card)
    optional(draw, "source", field(32), card)
    return card


@st.composite
def bitmaps(draw) -> Bitmap:
    w = draw(st.integers(1, 64))
    h = draw(st.integers(1, 64))
    frames = draw(st.integers(1, 4))
    colors = draw(st.integers(1, 16))
    palette = draw(st.lists(st.integers(0, 0xFFFF), min_size=colors, max_size=colors))
    seed = draw(st.integers(0, 2**31))
    grid = np.random.default_rng(seed).integers(0, colors, (frames, h, w), np.uint8)
    blocky = draw(st.booleans())
    if blocky:
        grid = grid // max(1, colors // 2) * max(1, colors // 2)
        grid = np.minimum(grid, colors - 1).astype(np.uint8)
    clear = draw(st.one_of(st.none(), st.integers(0, colors - 1)))
    scale = draw(st.integers(1, 8))
    return build(palette, grid, draw(st.integers(1, 12)), scale, clear)


@st.composite
def images(draw) -> dict:
    bitmap = draw(bitmaps())
    card = {
        "kind": "image",
        "layout": draw(st.sampled_from(limits.IMAGE_LAYOUTS)),
        "bitmap": bitmap.meta("b" + str(draw(st.integers(0, 999)))),
        "blob": bitmap.blob,
        "elapsed_ms": draw(st.integers(0, 5000)),
    }
    for key, limit in (("title", 24), ("caption", 48), ("source", 32)):
        optional(draw, key, field(limit), card)
    return card


def visuals():
    return st.one_of(charts(), stats(), scores(), tables(), images())


def message(card: dict) -> dict:
    data = {k: v for k, v in card.items() if k not in ("kind", "blob", "elapsed_ms")}
    return {"type": "card", "turn_id": "t1", "kind": card["kind"], "data": data}


@st.composite
def mutated(draw) -> dict:
    sent = message(draw(st.one_of(charts(), stats(), scores(), tables(), images())))
    value = draw(JSON_VALUES)
    target = sent["data"]
    for _ in range(draw(st.integers(0, 2))):
        nested = [
            v
            for v in (target.values() if isinstance(target, dict) else target)
            if isinstance(v, (dict, list)) and v
        ]
        if not nested:
            break
        target = draw(st.sampled_from(nested))
    if isinstance(target, dict):
        keys = list(target) + ["extra"]
        target[draw(st.sampled_from(keys))] = value
    else:
        target[draw(st.integers(0, len(target) - 1))] = value
    return sent


@st.composite
def chunk_messages(draw) -> dict:
    blob = draw(st.binary(min_size=1, max_size=5000))
    chunk = bitmap_chunks(
        replace(
            BASE,
            card={
                "kind": "image",
                "bitmap": {"id": "b1"},
                "blob": blob,
            },
        )
    )[0]
    chunk["turn_id"] = "t1"
    if draw(st.booleans()):
        key = draw(st.sampled_from(["id", "index", "count", "data", "extra"]))
        chunk[key] = draw(
            st.one_of(
                JSON_VALUES,
                st.text(alphabet="ABCDabcd0123+/=_-\n ", max_size=40),
                st.integers(-3, 12),
            )
        )
    return chunk


class VisualParserTests(unittest.TestCase):
    def setUp(self):
        self.renderer = HOST.renderer()

    def tearDown(self):
        self.renderer.close()

    @settings(SETTINGS, deadline=None)
    @given(visuals())
    def test_every_visual_card_within_limits_parses_and_draws_like_the_reference(
        self, card
    ):
        sent = message(card)
        self.assertEqual(verdict(sent), "show")
        scene = replace(BASE, state=RESPOND, content="card", card=card)
        self.renderer.set(scene)
        frame = self.renderer.render(scene.frame, full=True)
        self.assertEqual(differ(frame.pixels, render(scene).pixels()), "")
        self.assertLess(frame.items, 112)

    @settings(
        max_examples=500, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(mutated())
    def test_device_and_server_agree_on_any_visual_message(self, sent):
        got, why = self.renderer.parse(sent)
        expected = verdict(sent)
        if sent.get("kind") == "image" and expected == "show":
            self.assertEqual(got, "show", why)
        else:
            self.assertEqual(got, expected, why)

    @settings(
        max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(chunk_messages())
    def test_device_and_server_agree_on_any_bitmap_chunk(self, sent):
        got, why = self.renderer.parse(sent)
        self.assertEqual(got, verdict(sent), why)

    def test_designed_visual_screens_keep_the_layout_rules(self):
        for name, scene in SCENES.items():
            if not name.startswith("v"):
                continue
            self.renderer.set(scene)
            frame = self.renderer.render(scene.frame, full=True)
            self.assertEqual(layout_problems(frame.texts), [], name)
            self.assertEqual(differ(frame.pixels, render(scene).pixels()), "", name)


class BitmapDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.renderer = HOST.renderer()
        self.renderer.set(BASE)

    def tearDown(self):
        self.renderer.close()

    def send(self, card: dict, chunks: list[dict]) -> tuple[str, str]:
        for chunk in chunks:
            self.renderer.send({"op": "bitmap", "message": chunk})
        return self.renderer.parse(message(card))

    def cat(self) -> tuple[dict, list[dict]]:
        card = SCENES["v10-pixel-art"].card
        return card, bitmap_chunks(replace(BASE, card=card))

    def test_a_whole_picture_attaches(self):
        card, chunks = self.cat()
        got, why = self.send(card, chunks)
        self.assertEqual((got, why), ("show", ""))

    def test_a_picture_with_a_flipped_bit_is_dropped(self):
        card, chunks = self.cat()
        blob = bytearray(card["blob"])
        blob[len(blob) // 2] ^= 0x10
        broken = dict(card, blob=bytes(blob))
        got, why = self.send(card, bitmap_chunks(replace(BASE, card=broken)))
        self.assertEqual(got, "show")
        self.assertIn("checksum", why)

    def test_a_refused_picture_is_used_up_so_a_repeat_card_finds_nothing(self):
        card, chunks = self.cat()
        broken = dict(card, bitmap=dict(card["bitmap"], crc=card["bitmap"]["crc"] ^ 1))
        got, why = self.send(broken, chunks)
        self.assertIn("checksum", why)
        got, why = self.send(card, [])
        self.assertIn("never arrived", why)
        got, why = self.send(card, chunks)
        self.assertEqual((got, why), ("show", ""))
        got, why = self.send(card, [])
        self.assertIn("never arrived", why)

    def test_a_card_whose_chunks_never_came_is_dropped(self):
        card, _ = self.cat()
        got, why = self.send(card, [])
        self.assertIn("never arrived", why)

    def test_a_missing_middle_chunk_drops_the_picture(self):
        bitmap = Bitmap(
            224, 184, 1, 1, 1, 256, None, zlib.compress(np.random.bytes(20000), 0)
        )
        card = {"kind": "image", "bitmap": bitmap.meta("big"), "blob": bitmap.blob}
        chunks = bitmap_chunks(replace(BASE, card=card))
        self.assertGreater(len(chunks), 2)
        got, why = self.send(card, chunks[:1] + chunks[2:])
        self.assertIn("never arrived", why)

    def test_a_stream_that_inflates_short_or_long_is_dropped(self):
        card, _ = self.cat()
        meta = dict(card["bitmap"])
        for size in (meta["w"] * meta["h"] - 1, meta["w"] * meta["h"] + 1):
            blob = zlib.compress(bytes(meta["colors"] * 2 + size * meta["frames"]), 9)
            meta.update(bytes=len(blob), crc=zlib.crc32(blob))
            broken = dict(card, bitmap=dict(meta), blob=blob)
            got, why = self.send(broken, bitmap_chunks(replace(BASE, card=broken)))
            self.assertIn("inflate", why)

    def test_an_index_past_the_palette_is_dropped(self):
        card, _ = self.cat()
        meta = dict(card["bitmap"])
        pixels = bytearray(meta["w"] * meta["h"] * meta["frames"])
        pixels[7] = meta["colors"]
        blob = zlib.compress(bytes(meta["colors"] * 2) + bytes(pixels), 9)
        meta.update(bytes=len(blob), crc=zlib.crc32(blob))
        broken = dict(card, bitmap=meta, blob=blob)
        got, why = self.send(broken, bitmap_chunks(replace(BASE, card=broken)))
        self.assertIn("color it does not list", why)

    def test_random_bytes_never_attach_and_the_board_keeps_drawing(self):
        rng = np.random.default_rng(7)
        card, _ = self.cat()
        for _ in range(60):
            blob = rng.bytes(int(rng.integers(1, 9000)))
            meta = dict(card["bitmap"], bytes=len(blob), crc=zlib.crc32(blob))
            broken = dict(card, bitmap=meta, blob=blob)
            got, why = self.send(broken, bitmap_chunks(replace(BASE, card=broken)))
            self.assertEqual(got, "show")
            self.assertNotEqual(why, "")
        frame = self.renderer.render(0, full=True)
        self.assertEqual(frame.pixels.shape, (320, 240))


class EncoderTests(unittest.TestCase):
    def test_pixel_art_round_trips_through_its_blob(self):
        art = pixel_art(
            [["ab.", ".ba"], ["ba.", ".ab"]], {"a": "#FF0000", "b": "#00FF00"}
        )
        raw = zlib.decompress(art.blob)
        self.assertEqual(len(raw), art.colors * 2 + 2 * 2 * 3)
        self.assertEqual(art.clear, 2)
        self.assertEqual(art.scale, 8)

    def test_pixel_art_rejects_what_the_board_would_refuse(self):
        with self.assertRaises(BitmapError):
            pixel_art([["x"]], {"a": "#FF0000"})
        with self.assertRaises(BitmapError):
            pixel_art([["a" * 65]], {"a": "#FF0000"})
        with self.assertRaises(BitmapError):
            pixel_art([["a"]] * 9, {"a": "#FF0000"})
        with self.assertRaises(BitmapError):
            pixel_art([["a"]], {"a": "red"})

    @settings(SETTINGS, deadline=None)
    @given(bitmaps())
    def test_every_built_bitmap_passes_the_validator(self, bitmap):
        card = {"kind": "image", "bitmap": bitmap.meta("x"), "blob": bitmap.blob}
        self.assertEqual(verdict(message(card)), "show")
        for chunk in bitmap.chunks("x", "t1"):
            self.assertEqual(verdict(chunk), "show")


if __name__ == "__main__":
    unittest.main()
