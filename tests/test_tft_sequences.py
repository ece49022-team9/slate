import sys
import unittest
from dataclasses import replace
from pathlib import Path

from slate.screen.fixtures import ANSWER, BASE, NOTE, TASK
from slate.screen.host import Host
from slate.screen.screens import LISTEN, RESPOND, Outcome, render

sys.path.insert(0, str(Path(__file__).parent))
from test_display_cards import message  # noqa: E402
from test_tft_screen import differ  # noqa: E402

HOST: Host | None = None
START = 1_000_000


def setUpModule() -> None:
    global HOST
    HOST = Host()


def tearDownModule() -> None:
    if HOST:
        HOST.close()


class SequenceTests(unittest.TestCase):
    def setUp(self):
        self.renderer = HOST.renderer()
        self.renderer.set(BASE)

    def tearDown(self):
        self.renderer.close()

    def shows(self, scene, label: str) -> None:
        got = self.renderer.render(scene.frame, full=True)
        self.assertEqual(differ(got.pixels, render(scene).pixels()), "", label)

    def test_a_late_outcome_never_turns_interrupted_into_done(self):
        interrupted = replace(BASE, content="outcome", outcome=Outcome("interrupted"))
        self.renderer.outcome("interrupted")
        self.shows(interrupted, "interrupted")
        for kind in ("completed", "unsuccessful", "unable_to_continue", "completed"):
            self.renderer.outcome(kind)
            self.shows(interrupted, f"interrupted after a late {kind}")
        self.renderer.state(LISTEN)
        self.renderer.outcome("completed")
        listening_done = replace(
            BASE, state=LISTEN, content="outcome", outcome=Outcome("completed")
        )
        self.shows(listening_done, "a new turn can finish")

    def test_a_replayed_announcement_clears_the_interrupted_turn(self):
        self.renderer.outcome("interrupted")
        self.renderer.clear()
        self.renderer.outcome("completed")
        self.shows(
            replace(BASE, content="outcome", outcome=Outcome("completed")), "replay"
        )

    def test_the_newer_of_a_note_and_a_card_wins(self):
        self.renderer.note(NOTE)
        self.renderer.parse(message(ANSWER))
        self.shows(replace(BASE, content="card", card=ANSWER), "card after note")
        self.renderer.note(NOTE)
        self.shows(replace(BASE, content="note", note=NOTE), "note after card")

    def test_an_answer_card_expires_after_its_ttl_unless_speaking(self):
        sent = dict(message(ANSWER), ttl_s=5)
        self.renderer.parse(sent)
        self.shows(replace(BASE, content="card", card=ANSWER), "fresh card")
        self.renderer.pin_ms(START + 4_999)
        self.shows(replace(BASE, content="card", card=ANSWER), "card at 4.999 s")
        self.renderer.pin_ms(START + 5_000)
        self.shows(BASE, "card gone at 5 s")
        self.renderer.clear()
        self.renderer.state(RESPOND)
        self.shows(
            replace(BASE, state=RESPOND), "an announcement turn clears the old card"
        )

    def test_a_timer_counts_down_and_clears_when_it_rings(self):
        timer = {
            "type": "card",
            "turn_id": "t",
            "kind": "timer",
            "data": {"label": "Tea", "total_s": 600, "remaining_s": 300},
        }
        self.renderer.parse(timer)
        state = {"label": "Tea", "total_s": 600, "rings_at": ""}
        for elapsed in (0, 10, 299):
            self.renderer.pin_ms(START + elapsed * 1000)
            shown = dict(state, remaining_s=300 - elapsed)
            scene = replace(BASE, content="card", card={"kind": "timer"}, timer=shown)
            self.shows(scene, f"timer after {elapsed} s")
        self.renderer.pin_ms(START + 300_000)
        self.shows(BASE, "timer rang")
        self.renderer.pin_ms(START + 300_000 + 2**32)
        self.shows(BASE, "timer stays gone past the 32-bit millisecond wrap")

    def test_a_running_timer_card_survives_an_announcement(self):
        timer = {
            "type": "card",
            "turn_id": "t",
            "kind": "timer",
            "data": {"label": "Tea", "total_s": 600, "remaining_s": 300},
        }
        self.renderer.parse(timer)
        self.renderer.clear()
        shown = {"label": "Tea", "total_s": 600, "remaining_s": 300, "rings_at": ""}
        scene = replace(BASE, content="card", card={"kind": "timer"}, timer=shown)
        self.shows(scene, "timer after an announcement")

    def test_the_mic_ring_pushes_four_thin_edges_not_the_screen(self):
        self.renderer.set(replace(BASE, frame=0))
        self.renderer.render(0, full=True)
        self.renderer.set(replace(BASE, frame=0, mic_live=True))
        got = self.renderer.render(0)
        pushed = sum(w * h for _, _, w, h in got.rects)
        self.assertLess(pushed, 320 * 240 // 4, got.rects)

    def test_the_task_pill_clears_when_every_step_is_done_or_it_goes_stale(self):
        self.renderer.parse(message(TASK))
        self.shows(replace(BASE, content="card", card=TASK, tasks=1), "task running")
        done = dict(TASK, steps=[{"text": "Booked", "state": "done"}])
        self.renderer.parse(message(done))
        self.shows(replace(BASE, content="card", card=done), "task finished, no pill")
        self.renderer.parse(dict(message(TASK), ttl_s=60))
        self.renderer.pin_ms(START + 60_000)
        self.shows(BASE, "task pill and card went stale")


if __name__ == "__main__":
    unittest.main()
