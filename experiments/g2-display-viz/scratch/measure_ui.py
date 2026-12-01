import zlib, json
import numpy as np
from slate.screen import screens, fixtures

prev = None
for name, scene in fixtures.SCENES.items():
    if not name.startswith(("08", "10", "11", "13", "14")):
        continue
    px = screens.render(scene).pixels()
    full = px.astype("<u2").tobytes()
    card = px[128:312, 8:232].astype("<u2").tobytes()
    framed = dict(scene.card or {})
    print(f"{name:18} full z={len(zlib.compress(full,9)):6d} card z={len(zlib.compress(card,9)):6d} json={len(json.dumps(framed,separators=(',',':'))) if scene.card else 0:5d}")
s1 = fixtures.SCENES["08-card-weather"]
from dataclasses import replace
a = screens.render(s1).pixels(); b = screens.render(replace(s1, frame=s1.frame+6, level=600)).pixels()
diff = np.argwhere(a != b)
y0,x0 = diff.min(0); y1,x1 = diff.max(0)+1
patch = b[y0:y1, x0:x1].astype("<u2").tobytes()
print("speaking orb change-only patch", (x1-x0, y1-y0), "z=", len(zlib.compress(patch, 9)))
