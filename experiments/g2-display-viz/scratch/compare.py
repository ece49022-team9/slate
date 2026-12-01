import sys
from dataclasses import replace
import numpy as np
from slate.screen.host import Host
from slate.screen.fixtures import SCENES
from slate.screen.screens import render
host = Host()
r = host.renderer()
bad = 0
names = [n for n in SCENES if not sys.argv[1:] or any(n.startswith(a) for a in sys.argv[1:])]
for name in names:
    scene = SCENES[name]
    r.set(scene)
    got = r.render(scene.frame, full=True).pixels
    want = render(scene).pixels()
    wrong = got != want
    if wrong.any():
        bad += 1
        ys, xs = np.nonzero(wrong)
        print(f"{name}: {int(wrong.sum())} px differ x {xs.min()}..{xs.max()} y {ys.min()}..{ys.max()}")
        np.save(f"/tmp/g2/out/{name}-got.npy", got); np.save(f"/tmp/g2/out/{name}-want.npy", want)
print("checked", len(names), "bad", bad)
r.close(); host.close()
