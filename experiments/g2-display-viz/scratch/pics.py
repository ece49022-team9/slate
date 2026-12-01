import asyncio, sys
from dataclasses import replace
import numpy as np
from PIL import Image
from slate.visuals.pictures import Pictures
from slate.screen import screens
from slate.screen.fixtures import BASE
from slate.screen.draw import rgb888
async def main():
    p = Pictures()
    out = []
    for coro in (p.search("Golden Gate Bridge"), p.album("Abbey Road Beatles"), p.map("West Lafayette, Indiana"), p.search("red panda")):
        try:
            pic = await coro
        except Exception as e:
            print("fail", e); continue
        print(pic.title, "|", pic.caption, "|", pic.source, len(pic.bitmap.blob), pic.bitmap.colors)
        card = {"kind": "image", "layout": "photo", "title": pic.title[:24], "caption": pic.caption[:48], "source": pic.source[:32], "bitmap": pic.bitmap.meta("x"), "blob": pic.bitmap.blob}
        out.append(rgb888(screens.render(replace(BASE, content="card", card=card)).pixels()))
    await p.close()
    im = np.concatenate(out, axis=1)
    Image.fromarray(im).resize((im.shape[1]*2, im.shape[0]*2), Image.NEAREST).save(sys.argv[1])
asyncio.run(main())
