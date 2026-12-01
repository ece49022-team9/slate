import sys
import numpy as np
from PIL import Image
from slate.screen import screens, fixtures
from slate.screen.draw import rgb888
names = [n for n in fixtures.SCENES if n[:2].isdigit() and int(n[:2]) >= 40]
ims = [rgb888(screens.render(fixtures.SCENES[n]).pixels()) for n in names]
rows = []
per = 4
gap = np.full((320, 6, 3), 40, np.uint8)
for i in range(0, len(ims), per):
    chunk = ims[i:i+per]
    while len(chunk) < per: chunk.append(np.zeros_like(ims[0]))
    row = np.concatenate(sum([[c, gap] for c in chunk], [])[:-1], axis=1)
    rows.append(row); rows.append(np.full((6, row.shape[1], 3), 40, np.uint8))
im = np.concatenate(rows[:-1], axis=0)
Image.fromarray(im).resize((im.shape[1]*2, im.shape[0]*2), Image.NEAREST).save(sys.argv[1])
print(names)
