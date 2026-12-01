import unittest
from dataclasses import replace

import numpy as np
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from slate.screen import assets, eyes
from slate.screen.draw import H, W
from slate.screen.fixtures import SCENES
from slate.screen.host import Host
from slate.screen.screens import HINTS, MARGIN, PAD, Outcome, Scene, render

HOST: Host | None = None
PHASES = [0, 17, 30, 45, 60, 89, 101]
PRINTABLE = st.characters(min_codepoint=32, max_codepoint=126)


def setUpModule() -> None:
    global HOST
    HOST = Host()


def tearDownModule() -> None:
    if HOST:
        HOST.close()


def text(limit: int, minimum: int = 0) -> st.SearchStrategy[str]:
    return st.text(PRINTABLE, min_size=minimum, max_size=limit)


def words(limit: int) -> st.SearchStrategy[str]:
    word = st.text(
        st.characters(min_codepoint=33, max_codepoint=126), min_size=1, max_size=14
    )
    return (
        st.lists(word, min_size=1, max_size=12).map(" ".join).map(lambda s: s[:limit])
    )


def field(limit: int) -> st.SearchStrategy[str]:
    return st.one_of(text(limit), words(limit))


SKIES = st.sampled_from(assets.WEATHER)
TEMPS = st.integers(-60, 140)


@st.composite
def cards(draw) -> dict:
    kind = draw(st.sampled_from(["answer", "weather", "list", "task", "confirm"]))
    if kind == "answer":
        return {
            "kind": kind,
            "label": draw(field(24)),
            "value": draw(field(10)),
            "sub": draw(field(24)),
            "title": draw(field(48)),
            "source": draw(field(32)),
        }
    if kind == "weather":
        hours = draw(
            st.lists(
                st.fixed_dictionaries({"at": field(4), "sky": SKIES, "temp": TEMPS}),
                max_size=4,
            )
        )
        return {
            "kind": kind,
            "place": draw(field(24)),
            "temp": draw(TEMPS),
            "sky": draw(SKIES),
            "text": draw(field(24)),
            "high": draw(TEMPS),
            "low": draw(TEMPS),
            "hours": hours,
        }
    if kind == "list":
        items = st.fixed_dictionaries(
            {
                "lead": field(8),
                "title": field(28),
                "sub": field(28),
                "tone": st.sampled_from(["info", "ok", "warn"]),
            }
        )
        return {
            "kind": kind,
            "label": draw(field(24)),
            "items": draw(st.lists(items, min_size=1, max_size=3)),
        }
    if kind == "task":
        steps = st.fixed_dictionaries(
            {"text": field(28), "state": st.sampled_from(["done", "active", "todo"])}
        )
        return {
            "kind": kind,
            "task_id": "t",
            "title": draw(field(32)),
            "steps": draw(st.lists(steps, max_size=3)),
            "since": draw(field(8)),
        }
    expires = draw(st.integers(1, 120))
    return {
        "kind": kind,
        "action": draw(field(24)),
        "to": draw(field(24)),
        "body": draw(field(96)),
        "expires_in_s": expires,
        "remaining_s": draw(st.integers(1, expires)),
    }


TIMERS = st.builds(
    lambda total, left, label, rings: {
        "label": label,
        "total_s": total,
        "remaining_s": max(1, min(total, left)),
        "rings_at": rings,
    },
    st.integers(1, 36000),
    st.integers(1, 36000),
    field(20),
    field(8),
)
GLANCES = st.fixed_dictionaries(
    {
        "weather": st.one_of(
            st.none(),
            st.fixed_dictionaries({"temp": TEMPS, "sky": SKIES, "text": field(24)}),
        ),
        "next": st.one_of(
            st.none(), st.fixed_dictionaries({"at": field(8), "title": field(32)})
        ),
    }
).map(lambda g: {key: value for key, value in g.items() if value is not None})
OUTCOMES = st.builds(
    Outcome,
    st.sampled_from(["completed", "unsuccessful", "unable_to_continue", "interrupted"]),
    field(24),
    field(40),
    field(96),
    field(32),
    st.booleans(),
)


@st.composite
def scenes(draw) -> Scene:
    content = draw(st.sampled_from(["", "", "note", "outcome", "card", "timer"]))
    scene = Scene(
        state=draw(st.integers(0, 6)),
        link=draw(st.sampled_from(["online", "online", "no_wifi", "no_cloud"])),
        mic_live=draw(st.booleans()),
        color=draw(st.one_of(st.none(), st.integers(0, 0xFFFFFF))),
        radius=draw(st.sampled_from([10.0, 20.5, 27.0, 33.0, 45.0])),
        frame=draw(st.integers(0, 10_000)),
        level=draw(st.integers(0, 1000)),
        epoch=draw(st.one_of(st.none(), st.integers(1_750_000_000, 1_900_000_000))),
        wifi=draw(st.integers(0, 3)),
        battery=draw(st.integers(-1, 100)),
        charging=draw(st.booleans()),
        live=draw(field(64)),
        asked=draw(field(64)),
        pairing=draw(st.one_of(st.none(), st.none(), st.integers(0, 999999))),
        approval=draw(st.sampled_from([False, False, False, True])),
        eye_from=draw(st.sampled_from(["", *eyes.EXPRESSIONS])),
        eye_since=draw(st.sampled_from([0, 1, 3, 7, 8, 100, 899, 900, 903, 908, 5000])),
        expression=draw(st.sampled_from(["", "", "", *eyes.EXPRESSIONS])),
        tasks=draw(st.integers(0, 3)),
        glance=draw(st.one_of(st.none(), GLANCES)),
        timer=draw(st.one_of(st.none(), TIMERS)),
        follow_ms=draw(st.sampled_from([0, 5000, 8000, 65000])),
        follow_elapsed=draw(st.integers(0, 70_000)),
        hint=draw(st.sampled_from(HINTS)),
        hint_elapsed=draw(st.sampled_from([0, 1, 1999, 2000, 5000])),
    )
    if scene.color is None:
        scene = replace(scene, radius=27.0)
    if content == "note":
        scene = replace(scene, content="note", note=draw(text(64, 1)))
    elif content == "outcome":
        scene = replace(scene, content="outcome", outcome=draw(OUTCOMES))
    elif content == "card":
        card = draw(cards())
        tasks = max(scene.tasks, 1) if card["kind"] == "task" else scene.tasks
        scene = replace(scene, content="card", card=card, tasks=tasks)
    elif content == "timer":
        scene = replace(
            scene, content="card", card={"kind": "timer"}, timer=draw(TIMERS)
        )
    if scene.content and scene.content != "outcome":
        outcome = draw(st.one_of(st.just(Outcome()), st.just(Outcome("completed"))))
        scene = replace(scene, outcome=outcome)
    return scene


def differ(first: np.ndarray, second: np.ndarray) -> str:
    wrong = first != second
    if not wrong.any():
        return ""
    ys, xs = np.nonzero(wrong)
    where = f"x {xs.min()}..{xs.max()}, y {ys.min()}..{ys.max()}"
    return f"{int(wrong.sum())} pixels differ in {where}"


def layout_problems(boxes) -> list[str]:
    problems = []
    for box in boxes:
        x0, y0, x1, y1 = (int(v) for v in box.ink)
        if x0 < MARGIN or x1 > W - MARGIN or y0 < 2 or y1 > H - 2:
            problems.append(f"text {box.ink} leaves the {MARGIN} px margin")
        if box.framed:
            fx0, fy0, fx1, fy1 = (int(v) for v in box.frame)
            if x1 > fx1 - PAD + 1 or y1 > fy1 - 4:
                problems.append(f"text {box.ink} leaves its card {box.frame}")
    for i, a in enumerate(boxes):
        for b in boxes[i + 1 :]:
            ax0, ay0, ax1, ay1 = a.ink
            bx0, by0, bx1, by1 = b.ink
            if ax0 < bx1 and bx0 < ax1 and ay0 < by1 and by0 < ay1:
                problems.append(f"texts {a.ink} and {b.ink} overlap")
    return problems


class ReferenceTests(unittest.TestCase):
    def test_every_designed_screen_matches_the_reference_at_every_phase(self):
        renderer = HOST.renderer()
        try:
            for name, scene in SCENES.items():
                for phase in PHASES:
                    shown = replace(scene, frame=phase)
                    renderer.set(shown)
                    got = renderer.render(phase, full=True)
                    want = render(shown).pixels()
                    self.assertEqual(
                        differ(got.pixels, want), "", f"{name} at frame {phase}"
                    )
        finally:
            renderer.close()

    def test_designed_screens_keep_text_inside_margins_and_cards(self):
        renderer = HOST.renderer()
        try:
            for name, scene in SCENES.items():
                renderer.set(scene)
                got = renderer.render(scene.frame, full=True)
                self.assertEqual(layout_problems(got.texts), [], name)
        finally:
            renderer.close()


class EyeTests(unittest.TestCase):
    def test_every_expression_tween_and_blink_matches_the_reference(self):
        renderer = HOST.renderer()
        try:
            for name in eyes.EXPRESSIONS:
                for base in (SCENES["01-idle"], SCENES["14-completed"]):
                    frames = [0, 61, eyes.BLINK_AT + 2, eyes.BLINK_AT + 3, 239]
                    for since, frame in [(100, f) for f in frames] + [
                        (k, 5) for k in range(9)
                    ]:
                        scene = replace(
                            base,
                            expression=name,
                            eye_from="sad",
                            eye_since=since,
                            frame=frame,
                        )
                        renderer.set(scene)
                        got = renderer.render(frame, full=True)
                        want = render(scene).pixels()
                        self.assertEqual(
                            differ(got.pixels, want), "", f"{name} {since} {frame}"
                        )
        finally:
            renderer.close()

    def test_offline_falls_asleep_and_breathes_slower(self):
        renderer = HOST.renderer()
        try:
            offline = SCENES["18-offline"]
            for since in (899, 900, 904, 908, 4000):
                for frame in (0, 31, 77):
                    scene = replace(offline, eye_since=since, frame=frame)
                    renderer.set(scene)
                    got = renderer.render(frame, full=True)
                    self.assertEqual(
                        differ(got.pixels, render(scene).pixels()), "", since
                    )
        finally:
            renderer.close()


class RandomSceneTests(unittest.TestCase):
    def setUp(self):
        self.renderer = HOST.renderer()

    def tearDown(self):
        self.renderer.close()

    @settings(
        max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(scenes())
    def test_firmware_equals_the_reference_for_any_scene(self, scene):
        self.renderer.set(scene)
        got = self.renderer.render(scene.frame, full=True)
        self.assertEqual(differ(got.pixels, render(scene).pixels()), "")

    @settings(
        max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(scenes())
    def test_no_text_crosses_its_card_or_the_margin(self, scene):
        self.renderer.set(scene)
        got = self.renderer.render(scene.frame, full=True)
        self.assertEqual(layout_problems(got.texts), [])


class IncrementalTests(unittest.TestCase):
    @settings(
        max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(
        st.lists(
            st.tuples(scenes(), st.lists(st.integers(1, 7), min_size=1, max_size=4)),
            min_size=1,
            max_size=5,
        )
    )
    def test_incremental_frames_equal_full_renders(self, steps):
        incremental = HOST.renderer()
        full = HOST.renderer()
        try:
            panel = np.zeros((H, W), np.uint16)
            first = True
            for scene, gaps in steps:
                incremental.set(scene)
                full.set(scene)
                frame = scene.frame
                for gap in gaps:
                    got = incremental.render(frame, full=first)
                    want = full.render(frame, full=True)
                    self.assertLessEqual(len(got.rects), 8)
                    for x, y, w, h in got.rects:
                        self.assertTrue(0 <= x and 0 <= y and x + w <= W and y + h <= H)
                        panel[y : y + h, x : x + w] = got.pixels[y : y + h, x : x + w]
                    self.assertEqual(differ(panel, want.pixels), "", f"frame {frame}")
                    first = False
                    frame += gap
        finally:
            incremental.close()
            full.close()

    def test_a_breathing_orb_pushes_only_its_box(self):
        renderer = HOST.renderer()
        try:
            scene = SCENES["01-idle"]
            renderer.set(scene)
            renderer.render(0, full=True)
            for frame in range(1, 40):
                got = renderer.render(frame)
                self.assertEqual(len(got.rects), 1)
                x, y, w, h = got.rects[0]
                self.assertGreaterEqual(y, 24)
                self.assertLessEqual(y + h, 226)
                self.assertLessEqual(w * h, 154 * 154)
        finally:
            renderer.close()

    def test_a_still_scene_pushes_nothing(self):
        renderer = HOST.renderer()
        try:
            scene = replace(SCENES["14-completed"], frame=0)
            renderer.set(scene)
            renderer.render(0, full=True)
            got = renderer.render(120)
            self.assertEqual(got.rects, [])
        finally:
            renderer.close()


class ContentTests(unittest.TestCase):
    def test_interrupted_beats_a_newer_note_and_never_shows_done(self):
        renderer = HOST.renderer()
        try:
            scene = replace(
                SCENES["07-note"],
                outcome=Outcome("interrupted"),
                link="no_wifi",
                content="note",
            )
            renderer.set(scene)
            got = renderer.render(30, full=True)
            want = render(replace(scene, content="outcome")).pixels()
            self.assertEqual(differ(got.pixels, want), "")
        finally:
            renderer.close()


if __name__ == "__main__":
    unittest.main()
