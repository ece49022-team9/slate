import unittest
from dataclasses import replace

from slate.screen.draw import H, W
from slate.screen.fixtures import FOLLOW_SCENE, RING_MS, SCENES
from slate.screen.screens import MARGIN, PAD, C, render


def problems(canvas) -> list[str]:
    found = []
    cards = [r for r in canvas.regions if r[0] == "card"]
    for text, x0, y0, x1, y1 in canvas.texts:
        if x0 < MARGIN or x1 > W - MARGIN or y0 < 2 or y1 > H - 2:
            found.append(f"{text!r} leaves the margin")
        for _, cx, cy, cw, ch in cards:
            inside = cx <= x0 < cx + cw and cy <= y0 < cy + ch
            if inside and (x1 > cx + cw - PAD + 1 or y1 > cy + ch - 4):
                found.append(f"{text!r} leaves its card")
    for i, a in enumerate(canvas.texts):
        for b in canvas.texts[i + 1 :]:
            if a[1] < b[3] and b[1] < a[3] and a[2] < b[4] and b[2] < a[4]:
                found.append(f"{a[0]!r} and {b[0]!r} overlap")
    others = [r for r in canvas.regions if r[0] in ("status", "card")]
    for _, ox, oy, ow, oh in (r for r in canvas.regions if r[0] == "orb"):
        if ox < 0 or oy < 0 or ox + ow > W or oy + oh > H:
            found.append("orb box leaves the screen")
        for kind, x, y, w, h in others:
            if ox < x + w and x < ox + ow and oy < y + h and y < oy + oh:
                found.append(f"orb box overlaps the {kind}")
    return found


class ReferenceLayoutTests(unittest.TestCase):
    def test_every_designed_screen_keeps_the_layout_rules(self):
        for name, scene in SCENES.items():
            for frame in range(0, 120, 6):
                canvas = render(replace(scene, frame=frame))
                self.assertEqual(problems(canvas), [], f"{name} at frame {frame}")

    def test_loudest_set_orb_stays_inside_the_stage(self):
        scene = SCENES["28-set-orb"]
        for level in (0, 1000):
            canvas = render(replace(scene, level=level, state=1))
            self.assertEqual(problems(canvas), [])

    def test_the_follow_ring_shrinks_smoothly_to_nothing(self):
        ended = render(replace(FOLLOW_SCENE, follow_elapsed=RING_MS)).pixels()
        counts = []
        for elapsed in range(0, RING_MS + 1, RING_MS // 100):
            shown = render(replace(FOLLOW_SCENE, follow_elapsed=elapsed)).pixels()
            counts.append(int((shown != ended).sum()))
        self.assertEqual(counts[-1], 0)
        self.assertGreater(counts[0], 400)
        self.assertEqual(counts, sorted(counts, reverse=True))
        steps = [a - b for a, b in zip(counts, counts[1:], strict=False)]
        self.assertLess(max(steps), counts[0] // 20)

    def test_the_follow_ring_is_not_the_mic_cyan(self):
        shown = render(SCENES["51-follow-50"]).pixels()
        self.assertIn(C["follow"], shown)
        self.assertNotIn(C["listen"], shown)


if __name__ == "__main__":
    unittest.main()
