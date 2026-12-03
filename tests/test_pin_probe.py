import sys
import unittest

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.board import ROOT, load

sys.path.insert(0, str(ROOT / "scripts"))

import pin_probe


class PinProbeTest(unittest.TestCase):
    def test_never_touches_usb_flash_or_psram_pins(self):
        board, _ = load()
        gpios = set(pin_probe.pins(board))
        self.assertFalse(gpios & pin_probe.SKIP)
        self.assertIn(16, gpios)
        self.assertIn(48, gpios)

    def test_script_restores_every_pad_it_changes(self):
        text = pin_probe.script([16, 48])
        for gpio in (16, 48):
            mux = f"{pin_probe.IO_MUX + 4 * gpio:#x}"
            self.assertEqual(text.count(f"wr {mux} $mux\n"), 1)
        self.assertTrue(text.rstrip().endswith("resume\nshutdown"))

    def test_driven_pin_that_reads_back_wrong_is_a_fault(self):
        state, verdict = pin_probe.judge("speaker.sd", 0x1A00, 256, 1, 1, 0, 0, 0)
        self.assertTrue(verdict.startswith("FAULT"))
        self.assertIn("set high, reads low", state)

    def test_undriven_input_that_follows_the_pulls_is_floating(self):
        _, verdict = pin_probe.judge("power.sense", 0x1A00, 256, 0, 0, 1, 1, 0)
        self.assertTrue(verdict.startswith("floating"))

    @settings(deadline=None)
    @given(st.integers(0, 1), st.sampled_from([pin_probe.SIMPLE_OUT, 27, 101]))
    def test_driven_pin_that_reads_back_right_is_ok(self, level, sel):
        _, verdict = pin_probe.judge("x", 0x1A00, sel, 1, level, level, level, level)
        self.assertEqual(verdict, "ok")

    def test_parses_openocd_hex_mux(self):
        match = pin_probe.LINE.match("PIN 16 0x1a00 256 1 1 1 1 1")
        self.assertIsNotNone(match)


if __name__ == "__main__":
    unittest.main()
