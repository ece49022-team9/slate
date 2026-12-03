import base64
import json
import os
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from slate.screen.assets import ROOT
from slate.screen.cards import BITMAP_CHUNK
from slate.screen.draw import H, W
from slate.screen.screens import HINTS, Scene

FIRMWARE = ROOT / "firmware/main"
HARNESS = ROOT / "tests/tft/harness.cpp"
JSON_LIBS = [
    ROOT / "firmware/.pio/libdeps/sim-tft/ArduinoJson/src",
    ROOT / "firmware/.pio/libdeps/slate-s3-voice-test-tft/ArduinoJson/src",
]
FREERTOS = """
#pragma once
typedef int portMUX_TYPE;
#define portMUX_INITIALIZER_UNLOCKED 0
#define portENTER_CRITICAL(lock) (void)(lock)
#define portEXIT_CRITICAL(lock) (void)(lock)
"""
SOURCES = [
    "display.cpp",
    "display_tft.cpp",
    "display_fixture.cpp",
    "card_parse.cpp",
    "tft_assets.cpp",
    "bitmap.cpp",
]
VERDICTS = ["show", "cancel", "reject"]
TEXT_RECORD = 18


@dataclass
class TextBox:
    ink: tuple[int, int, int, int]
    frame: tuple[int, int, int, int]
    framed: bool


@dataclass
class Render:
    pixels: np.ndarray
    rects: list[tuple[int, int, int, int]]
    texts: list[TextBox]
    items: int


def json_include() -> Path:
    for path in JSON_LIBS:
        if (path / "ArduinoJson.h").exists():
            return path
    raise RuntimeError(
        "slate.screen.host: ArduinoJson is missing; "
        "run make firmware FIRMWARE_ENV=sim-tft once"
    )


def build(directory: Path) -> Path:
    stubs = directory / "freertos"
    stubs.mkdir(parents=True, exist_ok=True)
    (stubs / "FreeRTOS.h").write_text(FREERTOS)
    binary = directory / "tft_host"
    command = [
        "clang++",
        "-std=c++17",
        "-O2",
        "-ffp-contract=off",
        "-DSLATE_TFT",
        f"-I{directory}",
        f"-I{FIRMWARE}",
        f"-I{json_include()}",
        *(str(FIRMWARE / name) for name in SOURCES),
        str(HARNESS),
        "-lz",
        "-o",
        str(binary),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"slate.screen.host: build failed\n{result.stderr}")
    return binary


def scene_input(scene: Scene) -> dict:
    data = asdict(scene)
    data["op"] = "set"
    data["outcome"] = asdict(scene.outcome)
    if scene.color is None:
        data.pop("color")
    if scene.epoch is None:
        data.pop("epoch")
    for key in ("card", "glance", "timer", "pairing"):
        if data[key] is None:
            data.pop(key)
    if isinstance(data.get("card"), dict):
        data["card"] = {k: v for k, v in data["card"].items() if k != "blob"}
    return data


def bitmap_chunks(scene: Scene) -> list[dict]:
    card = scene.card or {}
    if card.get("kind") != "image" or "blob" not in card:
        return []
    blob = card["blob"]
    parts = [blob[i : i + BITMAP_CHUNK] for i in range(0, len(blob), BITMAP_CHUNK)]
    return [
        {
            "type": "bitmap",
            "id": card["bitmap"]["id"],
            "index": index,
            "count": len(parts),
            "data": base64.b64encode(part).decode("ascii"),
        }
        for index, part in enumerate(parts)
    ]


class HostRenderer:
    def __init__(self, binary: Path):
        environment = dict(os.environ, TZ="UTC")
        self.process = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=environment,
        )

    def send(self, data: dict) -> None:
        assert self.process.stdin
        self.process.stdin.write((json.dumps(data) + "\n").encode())
        self.process.stdin.flush()

    def read(self, size: int) -> bytes:
        assert self.process.stdout
        data = self.process.stdout.read(size)
        if len(data) != size:
            raise RuntimeError("slate.screen.host: the harness stopped answering")
        return data

    def word(self) -> int:
        return int.from_bytes(self.read(4), "little")

    def set(self, scene: Scene) -> None:
        for chunk in bitmap_chunks(scene):
            self.send({"op": "bitmap", "message": chunk})
        self.send(scene_input(scene))

    def pin_ms(self, ms: int) -> None:
        self.send({"op": "pin_ms", "ms": ms})

    def outcome(self, kind: str) -> None:
        self.send({"op": "outcome", "kind": kind})

    def note(self, text: str) -> None:
        self.send({"op": "note", "text": text})

    def clear(self) -> None:
        self.send({"op": "clear"})

    def state(self, state: int) -> None:
        self.send({"op": "state", "state": state})

    def follow(self, window_ms: int) -> None:
        self.send({"op": "follow", "window_ms": window_ms})

    def hint(self, name: str) -> None:
        self.send({"op": "hint", "hint": HINTS.index(name)})

    def parse(self, message: dict) -> tuple[str, str]:
        self.send({"op": "parse", "message": message})
        verdict = self.word()
        why = self.read(self.word()).decode()
        return VERDICTS[verdict], why

    def render(self, frame: int, full: bool = False) -> Render:
        self.send({"op": "render", "frame": frame, "full": full})
        pixels = np.frombuffer(self.read(W * H * 2), "<u2").reshape(H, W).copy()
        rects = []
        for _ in range(self.word()):
            first, second = self.word(), self.word()
            rects.append((first & 0xFFFF, first >> 16, second & 0xFFFF, second >> 16))
        texts = []
        for _ in range(self.word()):
            values = np.frombuffer(self.read(TEXT_RECORD), "<i2")
            texts.append(
                TextBox(tuple(values[0:4]), tuple(values[4:8]), bool(values[8]))
            )
        return Render(pixels, rects, texts, self.word())

    def close(self) -> None:
        if self.process.stdin:
            self.process.stdin.close()
        self.process.wait(timeout=10)
        if self.process.stdout:
            self.process.stdout.close()


class Host:
    def __init__(self):
        self.directory = tempfile.TemporaryDirectory(prefix="slate-tft-host-")
        self.binary = build(Path(self.directory.name))

    def renderer(self) -> HostRenderer:
        return HostRenderer(self.binary)

    def close(self) -> None:
        self.directory.cleanup()
