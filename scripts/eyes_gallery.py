import argparse
import random
from dataclasses import replace
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from slate.screen import eyes
from slate.screen.assets import FONTS, ROOT
from slate.screen.draw import rgb888
from slate.screen.fixtures import BASE, SCENES
from slate.screen.screens import Scene, render

FRAME_MS = 30
REFERENCE = ROOT / ".local/sprint3/eyes-reference-expressions.png"
SHARED = Path.home() / "Code/slate/.local/sprint3/eyes-reference-expressions.png"
ORDER = [
    "neutral",
    "attentive",
    "surprised",
    "excited",
    "happy",
    "laughing",
    "angry",
    "sad",
    "scared",
    "suspicious",
    "confused",
    "curious",
    "proud",
    "shy",
    "unimpressed",
    "sleepy",
]
LOOKS = {
    "idle: neutral": BASE,
    "listening: attentive": replace(BASE, state=1, mic_live=True, level=300),
    "thinking: curious": replace(BASE, state=3, live="Checking the forecast"),
    "speaking: excited": replace(
        BASE, state=4, level=400, asked="what's on my calendar"
    ),
    "done: happy": SCENES["14-completed"],
    "unsuccessful: sad": SCENES["15-unsuccessful"],
    "can't continue: confused": SCENES["16-unable"],
    "interrupted: surprised": SCENES["17-interrupted"],
    "approval: attentive": SCENES["21-approval"],
    "mic off: unimpressed": replace(BASE, state=2),
    "offline: sleepy": replace(BASE, link="no_wifi"),
    "offline after 27 s: asleep": replace(BASE, link="no_wifi", eye_since=2000),
    "error: scared": replace(BASE, state=5),
}


def image(scene: Scene) -> Image.Image:
    return Image.fromarray(rgb888(render(scene).pixels()))


def envelope(frames: int, seed: int) -> list[int]:
    rng = random.Random(seed)
    level, out, target = 0, [], 0
    for i in range(frames):
        if i % 6 == 0:
            target = (
                rng.choice([0, 200, 500, 800, 900, 600, 300])
                if (i // 30) % 4 != 3
                else 0
            )
        step = 3 * (target - level) // 5 if target > level else (target - level) // 5
        level += step
        out.append(level)
    return out


def gif(path: Path, scenes: list[Scene]) -> None:
    frames = [
        image(scene).convert("P", palette=Image.ADAPTIVE, colors=255)
        for scene in scenes
    ]
    frames[0].save(
        path,
        save_all=True,
        append_images=frames[1:],
        duration=FRAME_MS,
        loop=0,
        disposal=1,
    )


def sheet(path: Path) -> None:
    font = ImageFont.truetype(str(FONTS / "Inter-SemiBold.ttf"), 15)
    title = ImageFont.truetype(str(FONTS / "Inter-SemiBold.ttf"), 20)
    cols, gap = 5, 16
    tiles = list(LOOKS.items())
    rows = (len(tiles) + cols - 1) // cols
    out = Image.new(
        "RGB", (gap + cols * (240 + gap), 56 + rows * (320 + 30 + gap)), (24, 26, 30)
    )
    draw = ImageDraw.Draw(out)
    draw.text(
        (gap, 18),
        "Slate's states and their eyes, at rest, true pixels",
        font=title,
        fill=(235, 238, 243),
    )
    for i, (name, scene) in enumerate(tiles):
        x = gap + (i % cols) * (240 + gap)
        y = 56 + (i // cols) * (320 + 30 + gap)
        out.paste(image(replace(scene, frame=60)), (x, y))
        draw.text((x, y + 324), name, font=font, fill=(200, 205, 214))
    out.save(path)


def transitions() -> list[Scene]:
    steps = [
        ("idle", BASE, "neutral"),
        ("listening", replace(BASE, state=1, mic_live=True, level=300), "attentive"),
        ("thinking", replace(BASE, state=3, live="Checking the forecast"), "curious"),
        ("speaking", replace(BASE, state=4, level=300), "excited"),
        ("done", SCENES["14-completed"], "happy"),
        ("unsuccessful", SCENES["15-unsuccessful"], "sad"),
        ("can't continue", SCENES["16-unable"], "confused"),
        ("interrupted", SCENES["17-interrupted"], "surprised"),
        ("offline", replace(BASE, link="no_wifi"), "sleepy"),
        ("idle again", BASE, "neutral"),
    ]
    out, frame, previous = [], 0, ""
    for _, scene, name in steps:
        for since in range(40):
            out.append(replace(scene, frame=frame, eye_from=previous, eye_since=since))
            frame += 1
        previous = name
    return out


def filmstrip(path: Path) -> None:
    changes = [
        ("idle to listening", BASE, replace(BASE, state=1, mic_live=True), "neutral"),
        (
            "listening to thinking",
            replace(BASE, state=1),
            replace(BASE, state=3),
            "attentive",
        ),
        (
            "thinking to speaking",
            replace(BASE, state=3),
            replace(BASE, state=4),
            "curious",
        ),
        ("speaking to done", replace(BASE, state=4), SCENES["14-completed"], "excited"),
        (
            "done to unsuccessful",
            SCENES["14-completed"],
            SCENES["15-unsuccessful"],
            "happy",
        ),
        ("to can't continue", SCENES["15-unsuccessful"], SCENES["16-unable"], "sad"),
        ("to interrupted", SCENES["16-unable"], SCENES["17-interrupted"], "confused"),
        ("idle to offline", BASE, replace(BASE, link="no_wifi"), "neutral"),
        ("blink", BASE, BASE, ""),
    ]
    font = ImageFont.truetype(str(FONTS / "Inter-SemiBold.ttf"), 14)
    cell, gap = 120, 6
    out = Image.new(
        "RGB", (190 + 10 * (cell + gap), 20 + len(changes) * (cell + gap)), (24, 26, 30)
    )
    draw = ImageDraw.Draw(out)
    for row, (label, _, after, previous) in enumerate(changes):
        y = 20 + row * (cell + gap)
        draw.text((10, y + cell // 2 - 8), label, font=font, fill=(200, 205, 214))
        for step in range(10):
            if label == "blink":
                scene = replace(after, frame=eyes.BLINK_AT - 1 + step)
            else:
                scene = replace(after, frame=40, eye_from=previous, eye_since=step)
            full = image(scene)
            box = (59, 72, 179, 192) if not after.content else (2, 25, 102, 125)
            crop = full.crop(box).resize((cell, cell), Image.NEAREST)
            out.paste(crop, (190 + step * (cell + gap), y))
    out.save(path)


def side_by_side(path: Path) -> None:
    font = ImageFont.truetype(str(FONTS / "Inter-SemiBold.ttf"), 15)
    reference = Image.open(REFERENCE if REFERENCE.exists() else SHARED).convert("RGB")
    xs, ys = [93, 257, 420, 582], [85, 270, 456, 640]
    cell_w, cell_h, gap = 300, 160, 14
    out = Image.new(
        "RGB", (gap + 4 * (cell_w + gap), 40 + 4 * (cell_h + 26 + gap)), (24, 26, 30)
    )
    draw = ImageDraw.Draw(out)
    draw.text(
        (gap, 12),
        "Reference (left) and Slate's orb (right) for each expression",
        font=font,
        fill=(235, 238, 243),
    )
    for i, name in enumerate(ORDER):
        x = gap + (i % 4) * (cell_w + gap)
        y = 40 + (i // 4) * (cell_h + 26 + gap)
        rx, ry = xs[i % 4], ys[i // 4]
        crop = reference.crop((rx - 65, ry - 60, rx + 65, ry + 60)).resize((160, 148))
        out.paste(crop, (x, y))
        scene = replace(BASE, frame=60, expression=name)
        orb = image(scene).crop((59, 72, 179, 192)).resize((132, 132), Image.NEAREST)
        out.paste(orb, (x + 166, y + 8))
        draw.text((x, y + cell_h - 6), name, font=font, fill=(200, 205, 214))
    out.save(path)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    sheet(out / "expressions.png")
    side_by_side(out / "reference-side-by-side.png")
    filmstrip(out / "tweens.png")
    cycle = range(eyes.CYCLE)
    gif(out / "idle-blink-and-drift.gif", [replace(BASE, frame=f) for f in cycle])
    levels = envelope(eyes.CYCLE, 1)
    listening = replace(BASE, state=1, mic_live=True, live="what's the weather")
    gif(
        out / "listening.gif",
        [replace(listening, frame=f, level=levels[f]) for f in cycle],
    )
    thinking = replace(BASE, state=3, live="Checking the forecast")
    gif(out / "thinking.gif", [replace(thinking, frame=f) for f in cycle])
    levels = envelope(eyes.CYCLE, 2)
    speaking = replace(BASE, state=4, asked="what's on my calendar")
    gif(
        out / "speaking.gif",
        [replace(speaking, frame=f, level=levels[f]) for f in cycle],
    )
    sleeping = [
        replace(BASE, link="no_wifi", frame=f, eye_since=eyes.SLEEP_AFTER - 40 + f)
        for f in range(200)
    ]
    gif(out / "offline-sleepy-then-asleep.gif", sleeping)
    gif(
        out / "error-scared.gif",
        [
            replace(BASE, state=5, frame=f, eye_from="neutral", eye_since=f)
            for f in range(80)
        ],
    )
    gif(out / "every-state-in-turn.gif", transitions())
    header = [
        replace(SCENES["14-completed"], frame=f, eye_from="neutral", eye_since=f)
        for f in range(60)
    ] + [
        replace(SCENES["15-unsuccessful"], frame=60 + f, eye_from="happy", eye_since=f)
        for f in range(60)
    ]
    gif(out / "card-header-done-then-unsuccessful.gif", header)
    print(f"slate.eyes: wrote the sheet and GIFs to {out}")


if __name__ == "__main__":
    main()
