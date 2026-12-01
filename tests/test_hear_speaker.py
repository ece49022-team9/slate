import sys
import unittest

import numpy as np
from slate.board import ROOT

sys.path.insert(0, str(ROOT / "scripts"))

import hear_speaker


def room(tone_amplitude: float) -> np.ndarray:
    rate = hear_speaker.RATE
    t = np.arange(int(hear_speaker.SECONDS * rate)) / rate
    noise = np.random.default_rng(7).normal(0, 30, t.size)
    on = (t >= hear_speaker.TONE_AT) & (
        t < hear_speaker.TONE_AT + hear_speaker.TONE_LONG
    )
    return noise + on * tone_amplitude * np.sin(2 * np.pi * hear_speaker.TONE_HZ * t)


class HearSpeakerTest(unittest.TestCase):
    def test_hears_a_tone_well_above_the_room(self):
        above, _, _ = hear_speaker.judge(room(2000))
        self.assertGreater(above, hear_speaker.PASS_DB)

    def test_silence_does_not_pass(self):
        above, _, _ = hear_speaker.judge(room(0))
        self.assertLess(above, hear_speaker.PASS_DB)


if __name__ == "__main__":
    unittest.main()
