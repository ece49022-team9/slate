import asyncio, json
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from slate.screen import screens
from slate.screen.fixtures import BASE, SCENES
from slate.screen.draw import rgb888
from slate.visuals.pictures import Pictures
from slate.visuals import cards as vc

OUT = Path("/Users/sudarshan/Code/slate/.local/sprint3/viz")
local = datetime.now().astimezone()
EPOCH = int(local.timestamp() + local.utcoffset().total_seconds())
tiles = []
turns = [t for t in json.loads(Path("/tmp/g2/probe4/turns.json").read_text())["turns"] if "screen" in t]
for t in turns:
    tiles.append((f'"{t["request"]}"', np.asarray(Image.open(t["screen"]))))
bars = vc.plain_chart("Steps this week", [8200, 10400, 6100, 12000, 9100, 4000, 11000], ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"], "bar", "Apple Health, Dec 1", value="61K steps", highlight=6)
tiles.append(('show_chart bars (sample numbers)', rgb888(screens.render(replace(BASE, epoch=EPOCH, content="card", card={"kind": "chart", **bars["data"]})).pixels())))
tiles.append(('pixel cat, blink frame', rgb888(screens.render(replace(SCENES["v11-pixel-art-blink"], epoch=EPOCH)).pixels())))
tiles.append(('chart with the offline strip', rgb888(screens.render(replace(SCENES["v12-chart-offline"], epoch=EPOCH)).pixels())))
cols = 4
W, H, CAP, GAP = 480, 640, 46, 16
rows = (len(tiles) + cols - 1) // cols
sheet = Image.new("RGB", (cols * (W + GAP) + GAP, rows * (H + CAP + GAP) + GAP + 50), (24, 26, 30))
draw = ImageDraw.Draw(sheet)
font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 20)
title = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 24)
draw.text((GAP, 14), f"Slate visuals on the 240x320 TFT at 2x, real voice turns on slate-viz-exp, {local:%b %d %I:%M %p}", font=title, fill=(235, 237, 242))
for i, (caption, image) in enumerate(tiles):
    x = GAP + (i % cols) * (W + GAP)
    y = 50 + GAP + (i // cols) * (H + CAP + GAP)
    sheet.paste(Image.fromarray(image).resize((W, H), Image.NEAREST), (x, y))
    draw.text((x, y + H + 10), caption[:44], font=font, fill=(200, 204, 212))
OUT.mkdir(parents=True, exist_ok=True)
sheet.save(OUT / "contact-sheet.png")
print(len(tiles), OUT / "contact-sheet.png")
